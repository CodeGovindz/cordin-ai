"""Invoke runs AgentCore deployments on the harness runner (Task 9, ADR-0008/0009)."""

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, StopReason, TextDelta, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class FakeHarnessRunner:
    name = "agentcore_harness"
    bills_runtime = True

    def __init__(self, target: HarnessTarget, token: str, seen: list[tuple[HarnessTarget, str]]):
        seen.append((target, token))

    async def run(
        self, spec: AgentSpec, message: str, meter: UsageMeter
    ) -> AsyncGenerator[RunnerEvent, None]:
        try:
            meter.record(1_000, 100)
            yield TextDelta(text="from the harness")
            yield Usage(input_tokens=1_000, output_tokens=100)
            yield Done(stop_reason=StopReason.END_TURN)
        finally:
            meter.record_runtime(5)


class FakeMachineTokens:
    def token(self) -> str:
        return "machine-token"


@pytest.fixture
def seen() -> list[tuple[HarnessTarget, str]]:
    return []


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    seen: list[tuple[HarnessTarget, str]],
) -> FastAPI:
    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=lambda target, token: FakeHarnessRunner(target, token, seen),
        machine_tokens=FakeMachineTokens(),
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def published(owner: SignedIn, versions: int = 1) -> tuple[str, list[dict[str, Any]]]:
    agent_id = new_agent(owner)
    deployments = []
    for _ in range(versions):
        snapshot(owner, agent_id)
    for n in range(1, versions + 1):
        deployments.append(publish(owner, agent_id, n))
    return agent_id, deployments


def test_member_invoke_runs_on_the_live_slot_with_their_token(
    owner: SignedIn, seen: list[tuple[HarnessTarget, str]]
) -> None:
    agent_id, [deployment] = published(owner)

    body = owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"}).json()

    [(target, token)] = seen
    assert target.endpoint == "slot_a"
    assert target.harness_arn == deployment["manifest"]["harness_arn"]
    assert token.count(".") == 2  # the member's own Cognito access token (a JWT)
    assert body["text"] == "from the harness"
    # 605 for the tokens plus 5 s of runtime at 128 micro-USD a second.
    assert body["cost_micro_usd"] == 605 + 640
    run = owner.client.get(f"/v1/runs/{body['run_id']}").json()
    assert run["deployment_id"] == deployment["id"]


def test_rollback_moves_invoke_to_the_previous_slot(
    owner: SignedIn, seen: list[tuple[HarnessTarget, str]]
) -> None:
    agent_id, _ = published(owner, versions=2)
    owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"})
    owner.client.post(f"/v1/agents/{agent_id}/rollback")
    owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"})

    assert [t.endpoint for t, _ in seen] == ["slot_b", "slot_a"]


def test_api_key_invoke_uses_the_machine_token(
    owner: SignedIn, app: FastAPI, seen: list[tuple[HarnessTarget, str]]
) -> None:
    agent_id, _ = published(owner)
    key = owner.client.post(
        f"/v1/workspaces/{owner.tenant_id}/api-keys",
        json={"name": "bot", "agent_ids": [agent_id]},
    ).json()["key"]

    with TestClient(app) as bare:
        resp = bare.post(
            f"/v1/agents/{agent_id}/invoke",
            json={"message": "hi"},
            headers={"Authorization": f"Bearer {key}"},
        )

    assert resp.status_code == 200, resp.text
    assert [token for _, token in seen] == ["machine-token"]
