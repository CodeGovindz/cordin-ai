import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Environment, Settings
from cordin.main import create_app
from tests.support.bedrock import MODEL_ID, offline_runtime_client

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


@pytest.fixture(autouse=True)
def _isolate_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Offline tests must not see the developer's CORDIN_* settings or AWS identity.

    botocore reads AWS configuration when a client is created, so without this a unit
    test's behaviour would depend on whoever runs it. Live tests (@aws) keep the real
    AWS environment and only drop CORDIN_* overrides.
    """
    for name in list(os.environ):
        if name.startswith("CORDIN_"):
            monkeypatch.delenv(name)
    if request.node.get_closest_marker("aws") is not None:
        return
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    # Point the shared config files at empty paths so ~/.aws is never read.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def settings() -> Settings:
    return Settings(env=Environment.TEST, log_level="DEBUG", health_model_id=MODEL_ID)


@pytest.fixture(scope="session")
def _offline_bedrock_client(
    tmp_path_factory: pytest.TempPathFactory,
) -> "BedrockRuntimeClient":
    # Building a botocore client parses the service model (~0.5 s), so build one per
    # run. Session scope runs before the per-test env isolation, so isolate here too.
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.startswith("AWS_"):
                mp.delenv(name)
        empty = tmp_path_factory.mktemp("aws")
        mp.setenv("AWS_CONFIG_FILE", str(empty / "config"))
        mp.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty / "credentials"))
        return offline_runtime_client()


@pytest.fixture
def bedrock_stub(
    _offline_bedrock_client: "BedrockRuntimeClient",
) -> Iterator[tuple["BedrockRuntimeClient", Stubber]]:
    """An offline Bedrock client. Any call without a queued response fails the test.

    Each test gets a fresh Stubber; leaving the `with` block deactivates it.
    """
    client = _offline_bedrock_client
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def app(settings: Settings, bedrock_stub: tuple["BedrockRuntimeClient", Stubber]) -> FastAPI:
    return create_app(settings, bedrock_runtime=bedrock_stub[0])


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
