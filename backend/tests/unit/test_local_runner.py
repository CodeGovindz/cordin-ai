"""LocalStrandsRunner with a scripted model: the real Strands loop, no Bedrock."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from strands import ModelRetryStrategy
from strands.types.exceptions import ModelThrottledException

from cordin.domain.agents import AgentLimits, AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.models import ModelRef
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, StopReason, TextDelta, ToolCall, ToolResult, Usage
from cordin.runners.local_strands import LocalStrandsRunner, map_strands_event, strands_limits
from tests.support.agents import make_spec
from tests.support.scripted_model import ScriptedModel, Turn


async def collect(
    runner: LocalStrandsRunner, spec: AgentSpec, message: str = "hi"
) -> list[RunnerEvent]:
    return [event async for event in runner.run(spec, message, UsageMeter())]


def runner_for(model: ScriptedModel, retries: int = 1) -> LocalStrandsRunner:
    def factory(_: ModelRef) -> ScriptedModel:
        return model

    # retries=1 means a single attempt, so failure tests see the error immediately.
    return LocalStrandsRunner(
        factory,
        retry_strategy=lambda: ModelRetryStrategy(
            max_attempts=retries, initial_delay=0, max_delay=0
        ),
    )


def with_limits(spec: AgentSpec, **limits: Any) -> AgentSpec:
    # model_construct skips validation so tests can use a sub-second timeout.
    merged = AgentLimits.model_construct(**{**spec.limits.model_dump(), **limits})
    return spec.model_copy(update={"limits": merged})


@pytest.mark.anyio
async def test_text_reply_streams_then_usage_then_done() -> None:
    model = ScriptedModel([Turn(chunks=["Hel", "lo"], input_tokens=20, output_tokens=4)])

    events = await collect(runner_for(model), make_spec(instructions="Be brief."), "Say hello")

    assert events == [
        TextDelta(text="Hel"),
        TextDelta(text="lo"),
        Usage(input_tokens=20, output_tokens=4),
        Done(stop_reason=StopReason.END_TURN),
    ]
    assert model.calls[0]["system_prompt"] == "Be brief."
    assert model.calls[0]["messages"][-1]["content"] == [{"text": "Say hello"}]


@pytest.mark.anyio
async def test_a_long_history_does_not_use_up_the_token_budget() -> None:
    # Strands counts input tokens and checks between model calls. Without tools there is
    # one call, so what the history costs cannot stop a test chat.
    model = ScriptedModel([Turn(input_tokens=15_000, output_tokens=4)])
    history = [Exchange("q" * 1_000, "a" * 1_000, datetime.now(UTC)) for _ in range(20)]
    spec = with_limits(make_spec(), max_tokens_per_run=1_000)
    events = [e async for e in runner_for(model).run(spec, "hi", UsageMeter(), history)]
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)
    assert len(model.calls[0]["messages"]) == 41


@pytest.mark.anyio
async def test_meter_holds_usage_after_a_normal_run() -> None:
    model = ScriptedModel([Turn(input_tokens=40, output_tokens=7)])
    meter = UsageMeter()

    _ = [e async for e in runner_for(model).run(make_spec(), "hi", meter)]

    assert (meter.input_tokens, meter.output_tokens) == (40, 7)


@pytest.mark.anyio
async def test_meter_is_written_when_the_stream_is_closed_early() -> None:
    """Closing the stream (a client disconnect) skips the final Usage event; the meter
    must still get the runner's last known usage from its cleanup."""
    model = ScriptedModel([Turn(chunks=["a", "b"], input_tokens=40, output_tokens=7)])
    meter = UsageMeter(input_tokens=-1, output_tokens=-1)  # sentinel: must be overwritten

    stream = runner_for(model).run(make_spec(), "hi", meter)
    assert await anext(stream) == TextDelta(text="a")
    await stream.aclose()

    # The model call had not reported its usage yet, so Strands knows of 0 tokens.
    assert (meter.input_tokens, meter.output_tokens) == (0, 0)


@pytest.mark.anyio
async def test_max_tokens_stop_is_reported() -> None:
    model = ScriptedModel([Turn(stop_reason="max_tokens")])

    events = await collect(runner_for(model), make_spec())

    assert events[-1] == Done(stop_reason=StopReason.MAX_TOKENS)


def test_limits_come_from_the_spec() -> None:
    spec = make_spec(limits={"max_iterations": 4, "max_tokens_per_run": 5000})

    assert strands_limits(spec) == {"turns": 4, "total_tokens": 5000}


@pytest.mark.anyio
async def test_timeout_stops_the_run() -> None:
    model = ScriptedModel([Turn(delay_seconds=5)])
    spec = with_limits(make_spec(), timeout_seconds=0.2)

    events = await collect(runner_for(model), spec)

    assert events[-2] == Usage(input_tokens=0, output_tokens=0)
    assert events[-1] == Done(stop_reason=StopReason.TIMEOUT)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (ModelThrottledException("slow down"), "throttled"),
        (
            ClientError({"Error": {"Code": "AccessDeniedException"}}, "ConverseStream"),
            "model_access_denied",
        ),
        (EndpointConnectionError(endpoint_url="https://x"), "model_unreachable"),
        (RuntimeError("secret detail"), "internal_error"),
    ],
)
async def test_model_failures_become_error_events(exc: BaseException, code: str) -> None:
    model = ScriptedModel([Turn(raises=exc)])

    events = await collect(runner_for(model), make_spec())

    assert isinstance(events[-2], Usage)
    assert isinstance(events[-1], RunError)
    assert events[-1].code == code
    assert "secret detail" not in events[-1].message


# ---------------------------------------------------------------- pure mapping


def test_maps_tool_use_and_tool_result_messages() -> None:
    assistant = {
        "message": {
            "role": "assistant",
            "content": [
                {"text": "Checking."},
                {"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {"q": "x"}}},
            ],
        }
    }
    user = {
        "message": {
            "role": "user",
            "content": [
                {
                    "toolResult": {
                        "toolUseId": "t1",
                        "status": "error",
                        "content": [{"text": "boom"}],
                    }
                }
            ],
        }
    }

    assert list(map_strands_event(assistant)) == [
        ToolCall(tool_use_id="t1", name="lookup", input={"q": "x"})
    ]
    assert list(map_strands_event(user)) == [
        ToolResult(tool_use_id="t1", status="error", preview="boom")
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("limit_turns", StopReason.MAX_ITERATIONS),
        ("limit_total_tokens", StopReason.TOKEN_BUDGET),
        ("cancelled", StopReason.CANCELLED),
        ("guardrail_intervened", StopReason.CONTENT_FILTERED),
        ("something_new", StopReason.OTHER),
    ],
)
def test_result_maps_stop_reasons(raw: str, expected: StopReason) -> None:
    result = SimpleNamespace(
        stop_reason=raw,
        metrics=SimpleNamespace(accumulated_usage={"inputTokens": 5, "outputTokens": 2}),
    )

    assert list(map_strands_event({"result": result})) == [
        Usage(input_tokens=5, output_tokens=2),
        Done(stop_reason=expected),
    ]


def test_reasoning_text_is_not_streamed_as_answer() -> None:
    assert list(map_strands_event({"data": "thinking...", "reasoning": True})) == []


def test_force_stop_alone_is_not_terminal() -> None:
    # Strands re-raises the real exception right after force_stop; that decides the code.
    assert list(map_strands_event({"force_stop": True, "force_stop_reason": "x"})) == []


@pytest.mark.anyio
async def test_throttling_is_retried_within_the_policy() -> None:
    model = ScriptedModel([Turn(raises=ModelThrottledException("busy")), Turn(chunks=["ok"])])

    events = await collect(runner_for(model, retries=2), make_spec())

    assert TextDelta(text="ok") in events
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)
    assert len(model.calls) == 2


def test_default_retry_policy_is_bounded() -> None:
    from cordin.runners.local_strands import default_retry_strategy

    strategy = default_retry_strategy()

    assert strategy._max_attempts == 3
