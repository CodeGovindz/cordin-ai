"""Test chat over SSE, end to end: API -> service -> LocalStrandsRunner (scripted
model) -> DynamoDB Local run record."""

import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.models import ModelRef
from cordin.runners.local_strands import LocalStrandsRunner
from tests.conftest import make_auth_app
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, sign_in
from tests.support.dynamodb import LocalDynamo
from tests.support.scripted_model import ScriptedModel, Turn

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class ScriptedRunnerFactory:
    """Hands each run a fresh scripted model; tests queue the turns."""

    def __init__(self) -> None:
        self.turns: list[Turn] = []

    def __call__(self, _: ModelRef) -> ScriptedModel:
        turns, self.turns = self.turns or [Turn()], []
        return ScriptedModel(turns)


@pytest.fixture
def script() -> ScriptedRunnerFactory:
    return ScriptedRunnerFactory()


@pytest.fixture
def chat_app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    script: ScriptedRunnerFactory,
) -> FastAPI:
    return make_auth_app(
        settings, bedrock_stub[0], dynamodb_local, cognito, runner=LocalStrandsRunner(script)
    )


@pytest.fixture
def chat_api(chat_app: FastAPI, cognito: FakeCognito) -> Iterator[TestClient]:
    """A signed-in browser."""
    with sign_in(chat_app, cognito).client as client:
        yield client


def parse_sse(body: str) -> list[dict[str, Any]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        data = json.loads(lines["data"])
        assert data["type"] == lines["event"]
        events.append(data)
    return events


def create_agent(client: TestClient) -> str:
    resp = client.post("/v1/agents", json=spec_payload())
    agent_id: str = resp.json()["id"]
    return agent_id


def test_chat_streams_events_and_records_the_run(
    chat_api: TestClient, script: ScriptedRunnerFactory
) -> None:
    agent_id = create_agent(chat_api)
    script.turns = [Turn(chunks=["Hi", "!"], input_tokens=30, output_tokens=2)]

    resp = chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hello"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    assert [e["type"] for e in events] == [
        "run_started",
        "text_delta",
        "text_delta",
        "usage",
        "done",
    ]
    started = events[0]
    assert started["agent_id"] == agent_id
    assert started["agent_revision"] == 1

    run = chat_api.get(f"/v1/runs/{started['run_id']}").json()
    assert run["status"] == "succeeded"
    assert run["stop_reason"] == "end_turn"
    assert (run["input_tokens"], run["output_tokens"]) == (30, 2)
    assert run["ended_at"] is not None
    assert "tenant_id" not in run


def test_failed_run_is_recorded_as_failed(
    chat_api: TestClient, script: ScriptedRunnerFactory
) -> None:
    agent_id = create_agent(chat_api)
    script.turns = [Turn(raises=RuntimeError("internal detail"))]

    events = parse_sse(
        chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}).text
    )

    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "internal_error"
    run = chat_api.get(f"/v1/runs/{events[0]['run_id']}").json()
    assert (run["status"], run["error_code"]) == ("failed", "internal_error")


def test_unknown_agent_is_a_plain_404(chat_api: TestClient) -> None:
    resp = chat_api.post(
        f"/v1/agents/agt_{'0' * 32}/test-chat",
        json={"message": "x"},
    )

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


def test_runs_are_tenant_scoped(
    chat_api: TestClient, chat_app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id = create_agent(chat_api)
    other = sign_in(chat_app, cognito).client
    run_id = parse_sse(
        chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}).text
    )[0]["run_id"]

    assert other.get(f"/v1/runs/{run_id}").status_code == 404
    assert other.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}).status_code == 404


@pytest.mark.parametrize(
    "body", [{"message": ""}, {"message": "x" * 10_001}, {"message": "x", "model": {}}]
)
def test_invalid_chat_requests(chat_api: TestClient, body: dict[str, Any]) -> None:
    agent_id = create_agent(chat_api)

    resp = chat_api.post(f"/v1/agents/{agent_id}/test-chat", json=body)

    assert resp.status_code == 422
