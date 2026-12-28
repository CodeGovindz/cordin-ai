"""Agents with per-user connectors are sent a member's token that names the workspace
(Task 15, ADR-0016): a harness refuses a token issued for any other one (F116)."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_catalog_api import enable, github_agent
from tests.db.test_invoke_harness import FakeHarnessRunner
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import publish, snapshot
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


@pytest.fixture
def seen() -> list[tuple[HarnessTarget, str | None]]:
    return []


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    seen: list[tuple[HarnessTarget, str | None]],
) -> FastAPI:
    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=lambda target, token: FakeHarnessRunner(target, token, seen),
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def published(owner: SignedIn) -> str:
    enable(owner)
    agent_id = github_agent(owner)
    snapshot(owner, agent_id)
    assert publish(owner, agent_id, 1)["state"] == "live"
    return agent_id


def invoke(owner: SignedIn, agent_id: str) -> Any:
    return owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"})


def claims(token: str) -> dict[str, Any]:
    found: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return found


def refreshes(cognito: FakeCognito) -> int:
    return cognito.calls.count("GetTokensFromRefreshToken")


def test_the_token_names_the_agents_workspace_and_is_reused(
    owner: SignedIn, cognito: FakeCognito, seen: list[tuple[HarnessTarget, str | None]]
) -> None:
    agent_id = published(owner)
    assert invoke(owner, agent_id).status_code == 200
    assert invoke(owner, agent_id).status_code == 200
    tokens = [token for _, token in seen]
    assert all(t is not None and claims(t)["cordin_workspace"] == owner.tenant_id for t in tokens)
    assert tokens[0] == tokens[1]
    assert refreshes(cognito) == 1


def test_an_expiring_token_is_refreshed_for_the_workspace_again(
    owner: SignedIn, cognito: FakeCognito, seen: list[tuple[HarnessTarget, str | None]]
) -> None:
    agent_id = published(owner)
    invoke(owner, agent_id)
    cognito.clock.advance(timedelta(minutes=15))
    assert invoke(owner, agent_id).status_code == 200
    assert refreshes(cognito) == 2
    assert claims(str(seen[-1][1]))["cordin_workspace"] == owner.tenant_id


def test_a_pool_that_adds_no_claim_is_an_error_not_a_run(
    owner: SignedIn, cognito: FakeCognito, seen: list[tuple[HarnessTarget, str | None]]
) -> None:
    agent_id = published(owner)
    cognito.no_workspace_claim = True
    refused = invoke(owner, agent_id)
    assert refused.status_code == 503, refused.text
    assert seen == []


def test_a_revoked_refresh_token_ends_the_session(owner: SignedIn, cognito: FakeCognito) -> None:
    agent_id = published(owner)
    cognito.disabled_users.add(owner.sub)
    refused = invoke(owner, agent_id)
    assert refused.status_code == 401, refused.text
    assert owner.client.get("/v1/me").status_code == 401


def test_cognito_being_unreachable_keeps_the_session(owner: SignedIn, cognito: FakeCognito) -> None:
    agent_id = published(owner)
    cognito.unavailable = True
    assert invoke(owner, agent_id).status_code == 503
    cognito.unavailable = False
    assert invoke(owner, agent_id).status_code == 200
