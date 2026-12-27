"""Code Interpreter calls are charged an estimate on top of tokens and runtime (Task 11)."""

from collections.abc import AsyncGenerator, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.models import find_capability
from cordin.domain.runtime import code_interpreter_call_micro_usd, worst_case_runtime_micro_usd
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, StopReason, TextDelta, ToolCall, ToolResult, Usage
from tests.conftest import make_auth_app
from tests.db.test_invoke_harness import FakeMachineTokens
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.support.agents import make_spec
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

TOKENS_AND_RUNTIME = 605 + 640  # as in test_invoke_harness: 1,000/100 tokens, 5 s


class CallingRunner:
    """A harness run that makes `calls` Code Interpreter calls and one other tool call."""

    name = "agentcore_harness"
    bills_runtime = True

    def __init__(self, calls: int) -> None:
        self.calls = calls

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        try:
            meter.record(1_000, 100)
            for n in range(self.calls):
                yield ToolCall(tool_use_id=f"ci{n}", name="code_interpreter", input={})
                yield ToolResult(tool_use_id=f"ci{n}", status="success", preview="4")
            yield ToolCall(tool_use_id="t", name="todo_write", input={})
            yield TextDelta(text="done")
            yield Usage(input_tokens=1_000, output_tokens=100)
            yield Done(stop_reason=StopReason.END_TURN)
        finally:
            meter.record_runtime(5)


def app_with(
    calls: int,
    settings: Settings,
    bedrock: "BedrockRuntimeClient",
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> FastAPI:
    return make_auth_app(
        settings,
        bedrock,
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=lambda target, token: CallingRunner(calls),
        machine_tokens=FakeMachineTokens(),
    )


def run(owner: SignedIn, builtins: list[str]) -> dict[str, Any]:
    agent_id = new_agent(owner, builtin_tools=builtins)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)
    resp = owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "2+2?"})
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


@pytest.mark.parametrize("calls", [0, 1, 3])
def test_each_code_interpreter_call_is_charged_the_estimate(
    calls: int,
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    app = app_with(calls, settings, bedrock_stub[0], dynamodb_local, cognito)
    body = run(sign_in(app, cognito), ["code_interpreter", "todo_write"])
    expected = TOKENS_AND_RUNTIME + calls * code_interpreter_call_micro_usd()
    assert body["cost_micro_usd"] == expected
    assert body["usage_estimated"] is False


def test_the_reservation_covers_one_call_per_model_step(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    """A budget that covers a run without Code Interpreter, but not one call per model
    step on top, refuses only the agent that has it."""
    spec = make_spec()
    capability = find_capability(spec.model.provider, spec.model.model_id)
    assert capability is not None
    base = capability.worst_case_micro_usd(
        spec.limits.max_tokens_per_run
    ) + worst_case_runtime_micro_usd(spec.limits.timeout_seconds)
    between = base + spec.limits.max_iterations * code_interpreter_call_micro_usd() // 2
    tight = settings.model_copy(
        update={"budget_workspace_monthly_usd": Decimal(between) / 1_000_000}
    )
    app = app_with(1, tight, bedrock_stub[0], dynamodb_local, cognito)
    owner = sign_in(app, cognito)
    with_ci = new_agent(owner, builtin_tools=["code_interpreter"])  # 10 steps by default
    snapshot(owner, with_ci)
    publish(owner, with_ci, 1)
    refused = owner.client.post(f"/v1/agents/{with_ci}/invoke", json={"message": "hi"})
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["code"] == "budget_exceeded"

    without = new_agent(owner, builtin_tools=["todo_write"])
    snapshot(owner, without)
    publish(owner, without, 1)
    assert (
        owner.client.post(f"/v1/agents/{without}/invoke", json={"message": "hi"}).status_code == 200
    )
