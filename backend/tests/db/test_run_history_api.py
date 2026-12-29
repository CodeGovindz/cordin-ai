"""Run history (Task 16, ADR-0018): listing an agent's runs, what a run said, who may
read that, and when it goes."""

from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.api.security import WORKSPACE_HEADER
from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.lifecycle import spec_hash
from cordin.repositories.run_texts import RunTextRepository
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, StopReason, TextDelta, ToolCall, ToolResult, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import make_spec, spec_payload
from tests.support.auth import FakeCognito, SignedIn, browser, sign_in
from tests.support.dynamodb import TABLE, LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class Clock:
    def __init__(self) -> None:
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset


class ToolRunner:
    """Calls one tool, then answers. `fail` ends the run with an error instead."""

    bills_runtime = False

    def __init__(self, name: str = "local_strands") -> None:
        self.name = name

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        meter.record(100, 10)
        yield ToolCall(tool_use_id="t1", name="lookup", input={"ticket": "T-1", "note": "x" * 900})
        yield ToolResult(tool_use_id="t1", status="success", preview="owner: billing team")
        yield TextDelta(text="Ask ")
        yield TextDelta(text="billing.")
        yield Usage(input_tokens=100, output_tokens=10)
        if message == "fail":
            yield RunError(code="runtime_error", message="no")
            return
        yield Done(stop_reason=StopReason.END_TURN)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    clock: Clock,
) -> FastAPI:
    def harness(target: HarnessTarget, token: str | None) -> ToolRunner:
        return ToolRunner("agentcore_harness")

    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=harness,
        runner=ToolRunner(),
        clock=clock,
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def published(owner: SignedIn, **spec: Any) -> str:
    agent_id = new_agent(owner, **spec)
    snapshot(owner, agent_id)
    assert publish(owner, agent_id, 1)["state"] == "live"
    return agent_id


def ask(who: SignedIn, agent_id: str, message: str = "who?", **more: Any) -> str:
    resp = who.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": message, **more})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["run_id"])


def transcript(who: SignedIn, run_id: str, workspace: str | None = None) -> Any:
    headers = {WORKSPACE_HEADER: workspace} if workspace else {}
    return who.client.get(f"/v1/runs/{run_id}/transcript", headers=headers)


def error_code(resp: Any) -> tuple[int, str]:
    return resp.status_code, resp.json()["error"]["code"]


# ------------------------------------------------------------------ what is kept


def test_nothing_is_kept_unless_the_agent_records_runs(owner: SignedIn) -> None:
    run_id = ask(owner, published(owner))

    assert error_code(transcript(owner, run_id)) == (404, "run_text_not_found")


def test_a_recorded_run_keeps_the_message_answer_and_shortened_tool_calls(
    owner: SignedIn,
) -> None:
    run_id = ask(owner, published(owner, record_runs=True), "who owns T-1?")

    body = transcript(owner, run_id).json()

    assert (body["message"], body["answer"]) == ("who owns T-1?", "Ask billing.")
    assert body["conversation_id"] is None
    assert (body["tool_calls_left_out"], body["answer_cut"]) == (0, False)
    [tool] = body["tools"]
    assert (tool["name"], tool["status"], tool["result"]) == (
        "lookup",
        "success",
        "owner: billing team",
    )
    assert tool["input"].startswith('{"ticket": "T-1"')
    assert len(tool["input"]) == 500
    kept = datetime.fromisoformat(body["kept_until"]) - datetime.now(UTC)
    assert timedelta(days=29) < kept <= timedelta(days=30)


def test_a_failed_run_and_a_draft_test_chat_are_kept_too(owner: SignedIn) -> None:
    failed = ask(owner, published(owner, record_runs=True), "fail")
    draft = new_agent(owner, record_runs=True)
    chat = owner.client.post(f"/v1/agents/{draft}/test-chat", json={"message": "try"})
    assert chat.status_code == 200
    [listed] = owner.client.get(f"/v1/agents/{draft}/runs").json()["items"]

    assert transcript(owner, failed).json()["answer"] == "Ask billing."
    assert transcript(owner, listed["id"]).json()["message"] == "try"


def test_the_text_is_not_read_after_thirty_days(
    owner: SignedIn, dynamodb_local: LocalDynamo
) -> None:
    """DynamoDB deletes expired items late, so reading checks for itself."""
    agent_id = published(owner, record_runs=True)
    run_id = ask(owner, agent_id)
    later = Clock()
    texts = RunTextRepository(dynamodb_local.client, TABLE, clock=later)
    assert texts.get(owner.tenant_id, agent_id, run_id) is not None

    later.offset = timedelta(days=30, minutes=1)

    assert texts.get(owner.tenant_id, agent_id, run_id) is None


# ------------------------------------------------------------------ who may read it


def test_only_the_person_who_ran_it_reads_the_text(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id = published(owner, record_runs=True)
    member = invite_and_join(owner, app, cognito, "builder")
    ws = owner.tenant_id
    member.client.headers[WORKSPACE_HEADER] = ws
    theirs = ask(member, agent_id)
    mine = ask(owner, agent_id)

    assert transcript(member, theirs, ws).status_code == 200
    assert error_code(transcript(owner, theirs)) == (403, "run_text_private")
    assert error_code(transcript(member, mine, ws)) == (403, "run_text_private")
    # Status and cost are still for every member.
    assert owner.client.get(f"/v1/runs/{theirs}").status_code == 200


def test_owners_read_runs_made_with_api_keys_and_nobody_else(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id = published(owner, record_runs=True)
    ws = owner.tenant_id
    member = invite_and_join(owner, app, cognito, "builder")
    key = owner.client.post(
        f"/v1/workspaces/{ws}/api-keys", json={"name": "app", "agent_ids": [agent_id]}
    ).json()["key"]
    with browser(app) as client:
        client.cookies.clear()
        run_id = client.post(
            f"/v1/agents/{agent_id}/invoke",
            json={"message": "from the app"},
            headers={"Authorization": f"Bearer {key}"},
        ).json()["run_id"]

    assert transcript(owner, run_id).json()["message"] == "from the app"
    assert error_code(transcript(member, run_id, ws)) == (403, "run_text_private")


def test_a_private_run_says_the_same_whether_or_not_text_was_kept(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    member = invite_and_join(owner, app, cognito, "viewer")
    member.client.headers[WORKSPACE_HEADER] = owner.tenant_id
    unrecorded = ask(member, published(owner))

    assert error_code(transcript(owner, unrecorded)) == (403, "run_text_private")


# ------------------------------------------------------------------ deletion


def test_deleting_a_conversation_deletes_the_text_of_its_runs(owner: SignedIn) -> None:
    agent_id = published(owner, record_runs=True)
    chat = owner.client.post(f"/v1/agents/{agent_id}/conversations").json()["id"]
    in_chat = ask(owner, agent_id, conversation_id=chat)
    outside = ask(owner, agent_id)
    assert transcript(owner, in_chat).json()["conversation_id"] == chat

    deleted = owner.client.delete(f"/v1/agents/{agent_id}/conversations/{chat}")

    assert deleted.status_code == 204
    assert error_code(transcript(owner, in_chat)) == (404, "run_text_not_found")
    assert transcript(owner, outside).status_code == 200


def test_a_fault_in_keeping_text_leaves_the_run_settled(
    owner: SignedIn, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = published(owner, record_runs=True)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the table is unwell")

    monkeypatch.setattr(app.state.run_texts, "put", broken)

    run_id = ask(owner, agent_id)

    record = owner.client.get(f"/v1/runs/{run_id}").json()
    assert (record["status"], record["input_tokens"]) == ("succeeded", 100)
    assert error_code(transcript(owner, run_id)) == (404, "run_text_not_found")


def test_deleting_an_agent_deletes_the_text_of_its_runs(
    owner: SignedIn, dynamodb_local: LocalDynamo
) -> None:
    agent_id = published(owner, record_runs=True)
    run_id = ask(owner, agent_id)
    texts = RunTextRepository(dynamodb_local.client, TABLE, clock=Clock())
    assert texts.get(owner.tenant_id, agent_id, run_id) is not None

    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204

    assert texts.get(owner.tenant_id, agent_id, run_id) is None


# ------------------------------------------------------------------ the list


def test_runs_are_listed_newest_first_in_pages(owner: SignedIn) -> None:
    agent_id = published(owner)
    runs = [ask(owner, agent_id, f"q{n}") for n in range(3)]

    first = owner.client.get(f"/v1/agents/{agent_id}/runs", params={"limit": 2}).json()
    rest = owner.client.get(
        f"/v1/agents/{agent_id}/runs", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()

    assert [r["id"] for r in first["items"]] == [runs[2], runs[1]]
    assert [r["id"] for r in rest["items"]] == [runs[0]]
    assert rest["next_cursor"] is None
    assert first["items"][0]["started_by"] == owner.sub
    assert "answer" not in first["items"][0]


def test_a_list_needs_a_known_agent_and_a_real_cursor(owner: SignedIn) -> None:
    agent_id = published(owner)

    unknown = owner.client.get(f"/v1/agents/agt_{'0' * 32}/runs")
    forged = owner.client.get(f"/v1/agents/{agent_id}/runs", params={"cursor": "bm9wZQ"})

    assert unknown.status_code == 404
    assert error_code(forged) == (400, "invalid_cursor")


# ------------------------------------------------------------------ the setting


def test_reading_an_agent_and_saving_it_back_keeps_its_settings(owner: SignedIn) -> None:
    payload = spec_payload(memory=True, record_runs=True, builtin_tools=["code_interpreter"])
    made = owner.client.post("/v1/agents", json=payload)
    assert made.status_code == 201, made.text
    agent_id = made.json()["id"]
    read = owner.client.get(f"/v1/agents/{agent_id}").json()
    editable = {k: read[k] for k in AgentSpec.model_fields}

    saved = owner.client.put(
        f"/v1/agents/{agent_id}", json=editable, headers={"If-Match": '"1"'}
    ).json()

    assert (saved["memory"], saved["record_runs"], saved["builtin_tools"]) == (
        True,
        True,
        ["code_interpreter"],
    )


def test_leaving_the_setting_off_keeps_a_specs_hash() -> None:
    assert spec_hash(make_spec(record_runs=False)) == spec_hash(make_spec())
    assert spec_hash(make_spec(record_runs=True)) != spec_hash(make_spec())
