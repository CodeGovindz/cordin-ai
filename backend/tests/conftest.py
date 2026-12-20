import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Environment, Settings
from cordin.main import create_app
from cordin.repositories.agents import AgentRepository
from cordin.repositories.sessions import SessionRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from tests.support.auth import (
    FakeClock,
    FakeCognito,
    SignedIn,
    browser,
    build_auth_service,
    sign_in,
)
from tests.support.bedrock import MODEL_ID, offline_runtime_client
from tests.support.dynamodb import TABLE, LocalDynamo, local_client, running_dynamodb_local
from tests.support.tools import FakeTools, FakeUserTools, public_resolver

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_dynamodb import DynamoDBClient


@contextmanager
def _without_aws_config(tmp: Path) -> Iterator[None]:
    """botocore reads AWS env vars and ~/.aws when a client is created; hide both."""
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.startswith("AWS_"):
                mp.delenv(name)
        mp.setenv("AWS_CONFIG_FILE", str(tmp / "aws-config"))
        mp.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp / "aws-credentials"))
        mp.setenv("AWS_EC2_METADATA_DISABLED", "true")
        yield


@pytest.fixture(autouse=True)
def _isolate_env(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[None]:
    """Offline tests must not see the developer's CORDIN_* settings or AWS identity.

    Live tests (@aws) keep the real AWS environment and only drop CORDIN_* overrides.
    """
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.startswith("CORDIN_") and name != "CORDIN_DYNAMODB_LOCAL_DIR":
                mp.delenv(name)
        if request.node.get_closest_marker("aws") is not None:
            yield
            return
        with _without_aws_config(tmp_path):
            yield


@pytest.fixture
def anyio_backend() -> str:
    """Async tests (@pytest.mark.anyio) run on asyncio, the loop uvicorn uses."""
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        env=Environment.TEST, log_level="DEBUG", health_model_id=MODEL_ID, dynamodb_table=TABLE
    )


# ----------------------------------------------------------------------- Bedrock


@pytest.fixture(scope="session")
def _offline_bedrock_client(tmp_path_factory: pytest.TempPathFactory) -> "BedrockRuntimeClient":
    # Building a botocore client parses the service model (~0.5 s): build one per run.
    with _without_aws_config(tmp_path_factory.mktemp("aws")):
        return offline_runtime_client()


@pytest.fixture
def bedrock_stub(
    _offline_bedrock_client: "BedrockRuntimeClient",
) -> Iterator[tuple["BedrockRuntimeClient", Stubber]]:
    """An offline Bedrock client. Any call without a queued response fails the test."""
    with Stubber(_offline_bedrock_client) as stubber:
        yield _offline_bedrock_client, stubber
        stubber.assert_no_pending_responses()


# ----------------------------------------------------------------------- DynamoDB


@pytest.fixture(scope="session")
def dynamodb_local(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalDynamo]:
    """One in-memory DynamoDB Local (Java) per session, started only if a test needs it."""
    with _without_aws_config(tmp_path_factory.mktemp("aws")), running_dynamodb_local() as url:
        client = local_client(url)
        create_table(client, TABLE)
        yield LocalDynamo(endpoint=url, client=client)


@pytest.fixture(scope="session")
def unreachable_dynamodb(tmp_path_factory: pytest.TempPathFactory) -> "DynamoDBClient":
    """For tests that must not touch storage: any call fails to connect."""
    with _without_aws_config(tmp_path_factory.mktemp("aws")):
        return local_client("http://127.0.0.1:9")


@pytest.fixture
def tenant_id() -> str:
    # The in-memory database lives for the whole session; a fresh tenant per test
    # keeps tests independent without cleanup.
    return f"t-{uuid.uuid4().hex[:16]}"


@pytest.fixture
def agent_repo(dynamodb_local: LocalDynamo) -> AgentRepository:
    return AgentRepository(dynamodb_local.client, TABLE)


# ----------------------------------------------------------------------- app


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    unreachable_dynamodb: "DynamoDBClient",
) -> FastAPI:
    return create_app(settings, bedrock_runtime=bedrock_stub[0], dynamodb=unreachable_dynamodb)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


# ----------------------------------------------------------------------- sign-in


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def cognito(clock: FakeClock) -> FakeCognito:
    return FakeCognito(clock=clock)


@pytest.fixture
def sessions(dynamodb_local: LocalDynamo) -> SessionRepository:
    return SessionRepository(dynamodb_local.client, TABLE)


def make_auth_app(
    settings: Settings,
    bedrock: "BedrockRuntimeClient",
    dynamodb: LocalDynamo,
    cognito: FakeCognito,
    **kwargs: Any,
) -> FastAPI:
    sessions = SessionRepository(dynamodb.client, TABLE)
    workspaces = WorkspaceRepository(dynamodb.client, TABLE)
    service = build_auth_service(
        cognito, sessions, workspaces, idle=timedelta(hours=8), absolute=timedelta(days=7)
    )
    # DynamoDB Local lives for the whole session; a platform meter per app keeps one
    # test's spend from counting against another's platform budget.
    kwargs.setdefault(
        "usage", UsageRepository(dynamodb.client, TABLE, platform_id=uuid.uuid4().hex)
    )
    # Connectors work against an in-memory tool backend, without DNS (tests/support/tools).
    kwargs.setdefault("tools", FakeTools())
    kwargs.setdefault("user_tools", FakeUserTools())
    kwargs.setdefault("connector_resolver", public_resolver)
    return create_app(
        settings, bedrock_runtime=bedrock, dynamodb=dynamodb.client, auth_service=service, **kwargs
    )


@pytest.fixture
def auth_app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> FastAPI:
    """The API backed by DynamoDB Local, with sign-in against the fake Cognito."""
    return make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito)


@pytest.fixture
def api(auth_app: FastAPI) -> Iterator[TestClient]:
    """A browser that has not signed in."""
    with browser(auth_app) as test_client:
        yield test_client


@pytest.fixture
def user(auth_app: FastAPI, cognito: FakeCognito) -> Iterator[SignedIn]:
    """A signed-in browser with its own (personal) tenant."""
    signed_in = sign_in(auth_app, cognito)
    with signed_in.client:
        yield signed_in
