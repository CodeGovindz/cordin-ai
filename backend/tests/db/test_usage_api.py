"""Usage and budgets over the API (Task 6, ADR-0006): test chat is metered and refused
when a budget or limit is reached; members read usage; owners lower the budget."""

from typing import TYPE_CHECKING

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.runners.local_strands import LocalStrandsRunner
from tests.conftest import make_auth_app
from tests.db.test_test_chat_api import ScriptedRunnerFactory, create_agent, parse_sse
from tests.db.test_workspaces_api import invite_and_join
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo
from tests.support.scripted_model import Turn

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

# Worst case for the default agent: 20,000 tokens x $2.75/M (Nova 2 Lite output).
RESERVATION = 55_000


@pytest.fixture
def script() -> ScriptedRunnerFactory:
    return ScriptedRunnerFactory()


@pytest.fixture
def chat_settings(settings: Settings) -> Settings:
    return settings


@pytest.fixture
def chat_app(
    chat_settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    script: ScriptedRunnerFactory,
) -> FastAPI:
    return make_auth_app(
        chat_settings, bedrock_stub[0], dynamodb_local, cognito, runner=LocalStrandsRunner(script)
    )


@pytest.fixture
def owner(chat_app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(chat_app, cognito)


def usage_of(who: SignedIn, workspace: str) -> dict:  # type: ignore[type-arg]
    resp = who.client.get(f"/v1/workspaces/{workspace}/usage")
    assert resp.status_code == 200, resp.text
    body: dict = resp.json()  # type: ignore[type-arg]
    return body


def test_test_chat_is_metered(owner: SignedIn, script: ScriptedRunnerFactory) -> None:
    agent_id = create_agent(owner.client)
    script.turns = [Turn(input_tokens=1_000, output_tokens=100)]

    events = parse_sse(
        owner.client.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hi"}).text
    )

    run = owner.client.get(f"/v1/runs/{events[0]['run_id']}").json()
    assert (run["cost_micro_usd"], run["usage_estimated"]) == (605, False)
    assert run["started_by"] == owner.sub
    usage = usage_of(owner, owner.tenant_id)
    assert usage["workspace"]["spent_micro_usd"] == usage["you"]["spent_micro_usd"] == 605
    assert usage["workspace"]["runs"] == 1
    assert usage["workspace"]["reserved_micro_usd"] == 0
    assert usage["workspace"]["budget_micro_usd"] == 1_000_000
    assert usage["you"]["budget_micro_usd"] == 2_000_000
    assert len(usage["month"]) == 7


def test_exhausted_budget_refuses_the_run_before_it_starts(
    owner: SignedIn, script: ScriptedRunnerFactory
) -> None:
    agent_id = create_agent(owner.client)
    lowered = owner.client.put(
        f"/v1/workspaces/{owner.tenant_id}/budget", json={"monthly_micro_usd": RESERVATION - 1}
    )
    assert lowered.status_code == 200, lowered.text

    resp = owner.client.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hi"})

    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "budget_exceeded"
    assert resp.headers["content-type"].startswith("application/json")
    assert usage_of(owner, owner.tenant_id)["workspace"]["runs"] == 0


def test_budget_rules(owner: SignedIn, chat_app: FastAPI, cognito: FakeCognito) -> None:
    ws = owner.tenant_id
    builder = invite_and_join(owner, chat_app, cognito, "builder")
    viewer = invite_and_join(owner, chat_app, cognito, "viewer")

    for member in (builder, viewer):
        denied = member.client.put(f"/v1/workspaces/{ws}/budget", json={"monthly_micro_usd": 1})
        assert denied.status_code == 403
        assert usage_of(member, ws)["workspace"]["budget_micro_usd"] == 1_000_000

    above = owner.client.put(f"/v1/workspaces/{ws}/budget", json={"monthly_micro_usd": 1_000_001})
    assert (above.status_code, above.json()["error"]["code"]) == (400, "budget_above_default")

    lowered = owner.client.put(f"/v1/workspaces/{ws}/budget", json={"monthly_micro_usd": 250_000})
    assert lowered.json() == {"monthly_micro_usd": 250_000, "default_micro_usd": 1_000_000}
    assert usage_of(viewer, ws)["workspace"]["budget_micro_usd"] == 250_000

    reset = owner.client.put(f"/v1/workspaces/{ws}/budget", json={"monthly_micro_usd": None})
    assert reset.json()["monthly_micro_usd"] == 1_000_000

    for body in ({}, {"monthly_micro_usd": -1}, {"monthly_micro_usd": 1, "extra": 1}):
        assert owner.client.put(f"/v1/workspaces/{ws}/budget", json=body).status_code == 422


def test_usage_of_me_spans_my_workspaces(owner: SignedIn, script: ScriptedRunnerFactory) -> None:
    second = owner.client.post("/v1/workspaces", json={"name": "Second"}).json()["id"]
    for workspace in (owner.tenant_id, second):
        owner.client.headers["X-Workspace-Id"] = workspace
        agent_id = create_agent(owner.client)
        script.turns = [Turn(input_tokens=1_000, output_tokens=100)]
        owner.client.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hi"})

    usage = usage_of(owner, second)
    assert usage["workspace"]["spent_micro_usd"] == 605
    assert usage["you"]["spent_micro_usd"] == 1_210


class TestStartRate:
    @pytest.fixture
    def chat_settings(self, settings: Settings) -> Settings:
        return settings.model_copy(update={"run_starts_per_minute_per_user": 1})

    def test_second_start_in_a_minute_is_rate_limited(self, owner: SignedIn) -> None:
        agent_id = create_agent(owner.client)
        first = owner.client.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hi"})
        assert first.status_code == 200

        second = owner.client.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hi"})

        assert second.status_code == 429
        assert second.json()["error"]["code"] == "rate_limited"
        assert 1 <= int(second.headers["Retry-After"]) <= 60
