"""Test chat over SSE, end to end: API -> service -> LocalStrandsRunner (scripted
model) -> DynamoDB Local run record."""

import json
import uuid
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.models import ModelRef
from cordin.main import create_app
from cordin.runners.local_strands import LocalStrandsRunner
from tests.support.agents import spec_payload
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
def chat_api(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    script: ScriptedRunnerFactory,
) -> Iterator[TestClient]:
    app = create_app(
        settings,
        bedrock_runtime=bedrock_stub[0],
        dynamodb=dynamodb_local.client,
        runner=LocalStrandsRunner(script),
    )
    with TestClient(app) as client:
        yield client


def parse_sse(body: str) -> list[dict[str, Any]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        data = json.loads(lines["data"])
        assert data["type"] == lines["event"]
        events.append(data)
    return events


def create_agent(client: TestClient, tenant: str) -> str:
    resp = client.post("/v1/agents", json=spec_payload(), headers={"X-Dev-Tenant-Id": tenant})
    agent_id: str = resp.json()["id"]
    return agent_id


def test_chat_streams_events_and_records_the_run(
    chat_api: TestClient, tenant_id: str, script: ScriptedRunnerFactory
) -> None:
    agent_id = create_agent(chat_api, tenant_id)
    script.turns = [Turn(chunks=["Hi", "!"], input_tokens=30, output_tokens=2)]
    h = {"X-Dev-Tenant-Id": tenant_id}

    resp = chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "hello"}, headers=h)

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

    run = chat_api.get(f"/v1/runs/{started['run_id']}", headers=h).json()
    assert run["status"] == "succeeded"
    assert run["stop_reason"] == "end_turn"
    assert (run["input_tokens"], run["output_tokens"]) == (30, 2)
    assert run["ended_at"] is not None
    assert "tenant_id" not in run


def test_failed_run_is_recorded_as_failed(
    chat_api: TestClient, tenant_id: str, script: ScriptedRunnerFactory
) -> None:
    agent_id = create_agent(chat_api, tenant_id)
    script.turns = [Turn(raises=RuntimeError("internal detail"))]
    h = {"X-Dev-Tenant-Id": tenant_id}

    events = parse_sse(
        chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}, headers=h).text
    )

    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "internal_error"
    run = chat_api.get(f"/v1/runs/{events[0]['run_id']}", headers=h).json()
    assert (run["status"], run["error_code"]) == ("failed", "internal_error")


def test_unknown_agent_is_a_plain_404(chat_api: TestClient, tenant_id: str) -> None:
    resp = chat_api.post(
        f"/v1/agents/agt_{'0' * 32}/test-chat",
        json={"message": "x"},
        headers={"X-Dev-Tenant-Id": tenant_id},
    )

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


def test_runs_are_tenant_scoped(chat_api: TestClient, tenant_id: str) -> None:
    agent_id = create_agent(chat_api, tenant_id)
    h = {"X-Dev-Tenant-Id": tenant_id}
    other = {"X-Dev-Tenant-Id": f"t-{uuid.uuid4().hex[:16]}"}
    run_id = parse_sse(
        chat_api.post(f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}, headers=h).text
    )[0]["run_id"]

    assert chat_api.get(f"/v1/runs/{run_id}", headers=other).status_code == 404
    assert (
        chat_api.post(
            f"/v1/agents/{agent_id}/test-chat", json={"message": "x"}, headers=other
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "body", [{"message": ""}, {"message": "x" * 10_001}, {"message": "x", "model": {}}]
)
def test_invalid_chat_requests(chat_api: TestClient, tenant_id: str, body: dict[str, Any]) -> None:
    agent_id = create_agent(chat_api, tenant_id)

    resp = chat_api.post(
        f"/v1/agents/{agent_id}/test-chat", json=body, headers={"X-Dev-Tenant-Id": tenant_id}
    )

    assert resp.status_code == 422
