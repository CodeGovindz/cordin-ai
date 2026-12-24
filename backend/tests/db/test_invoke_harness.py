"""Invoke runs AgentCore deployments on the harness runner (Task 9, ADR-0008/0009)."""

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.drift import DriftClass, DriftFinding
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, StopReason, TextDelta, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/x"  # FakeBuilder's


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
    assert target.harness_arn == HARNESS_ARN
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


# ----------------------------------------------------------------- testing a candidate


def require_approval(owner: SignedIn, app: FastAPI, cognito: FakeCognito) -> SignedIn:
    second = invite_and_join(owner, app, cognito, "owner")
    resp = owner.client.put(
        f"/v1/workspaces/{owner.tenant_id}/settings", json={"require_approval": True}
    )
    assert resp.status_code == 200, resp.text
    return second


def events(resp: Any) -> list[str]:
    return [
        line.removeprefix("event: ") for line in resp.text.splitlines() if line.startswith("event:")
    ]


def test_a_candidate_awaiting_approval_is_tested_on_default(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, seen: list[tuple[HarnessTarget, str]]
) -> None:
    agent_id, [first] = published(owner)
    approver = require_approval(owner, app, cognito)
    snapshot(owner, agent_id)
    candidate = publish(owner, agent_id, 2)
    assert candidate["state"] == "awaiting_approval"

    resp = owner.client.post(
        f"/v1/agents/{agent_id}/deployments/{candidate['id']}/test-chat", json={"message": "hi"}
    )

    assert resp.status_code == 200, resp.text
    assert events(resp)[-1] == "done"
    [(target, token)] = seen
    assert (target.endpoint, target.harness_arn) == ("DEFAULT", HARNESS_ARN)
    assert token.count(".") == 2
    runs = [line for line in resp.text.splitlines() if '"run_started"' in line]
    assert '"version":2' in runs[0]

    # Neither the live deployment nor an approved one can be tested this way.
    live = owner.client.post(
        f"/v1/agents/{agent_id}/deployments/{first['id']}/test-chat", json={"message": "hi"}
    )
    assert (live.status_code, live.json()["error"]["code"]) == (409, "deployment_not_testable")
    approver.client.post(f"/v1/agents/{agent_id}/deployments/{candidate['id']}/approve")
    after = owner.client.post(
        f"/v1/agents/{agent_id}/deployments/{candidate['id']}/test-chat", json={"message": "hi"}
    )
    assert after.json()["error"]["code"] == "deployment_not_testable"


def test_viewers_cannot_test_a_candidate(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id, _ = published(owner)
    require_approval(owner, app, cognito)
    snapshot(owner, agent_id)
    candidate = publish(owner, agent_id, 2)
    viewer = invite_and_join(owner, app, cognito, "viewer")

    resp = viewer.client.post(
        f"/v1/agents/{agent_id}/deployments/{candidate['id']}/test-chat", json={"message": "hi"}
    )
    assert resp.status_code == 403


# ----------------------------------------------------------------- drift


def test_drift_blocks_publishing(owner: SignedIn, app: FastAPI) -> None:
    agent_id, [live] = published(owner)
    assert owner.client.get(f"/v1/agents/{agent_id}/drift").json() == {
        "drifted": False,
        "findings": [],
    }
    builder: FakeBuilder = app.state.publishing.builder
    builder.findings = [
        DriftFinding(
            drift_class=DriftClass.OUT_OF_BAND,
            deployment_id=live["id"],
            resource="endpoint slot_a",
            expected="version 1",
            actual="version 9",
        )
    ]

    report = owner.client.get(f"/v1/agents/{agent_id}/drift").json()
    snapshot(owner, agent_id)
    resp = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 2})

    assert report["drifted"] is True
    assert report["findings"][0]["resource"] == "endpoint slot_a"
    assert report["findings"][0]["blocking"] is True
    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "drift_detected")
    assert "endpoint slot_a" in resp.json()["error"]["message"]


def test_a_model_warning_does_not_block_publishing(owner: SignedIn, app: FastAPI) -> None:
    agent_id, [live] = published(owner)
    builder: FakeBuilder = app.state.publishing.builder
    builder.findings = [
        DriftFinding(
            drift_class=DriftClass.MODEL_LIFECYCLE,
            deployment_id=live["id"],
            resource="model x",
            expected="ACTIVE",
            actual="LEGACY",
        )
    ]
    report = owner.client.get(f"/v1/agents/{agent_id}/drift").json()
    snapshot(owner, agent_id)

    assert report["drifted"] is False
    assert publish(owner, agent_id, 2)["state"] == "live"


def test_releases_follow_builds_and_promotions(owner: SignedIn, app: FastAPI) -> None:
    published(owner, versions=3)
    builder: FakeBuilder = app.state.publishing.builder
    # Before each build (once the agent has a harness) and after each promotion: what
    # live, previous and the candidate run at that moment.
    assert builder.releases == [
        frozenset({1}),
        frozenset({1, 2}),
        frozenset({1, 2}),
        frozenset({1, 2, 3}),
        frozenset({2, 3}),
    ]


def test_deployments_never_show_aws_arns_or_the_account(owner: SignedIn) -> None:
    """Task 10d: harness, role and gateway ARNs name Cordin's AWS account."""
    agent_id, [deployment] = published(owner)
    one = owner.client.get(f"/v1/agents/{agent_id}/deployments/{deployment['id']}")
    listed = owner.client.get(f"/v1/agents/{agent_id}/deployments")
    for resp in (one, listed):
        assert resp.status_code == 200, resp.text
        assert "arn:aws" not in resp.text
        assert "000000000000" not in resp.text
    assert one.json()["manifest"]["harness_id"] == "cordin_dev_x-AbCdE12345"
