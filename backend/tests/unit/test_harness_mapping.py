"""Harness stream mapping, checked against the real streams recorded in R1."""

import json
from pathlib import Path
from typing import Any

import pytest

from cordin.runners.events import Done, RunError, StopReason, TextDelta, ToolCall, ToolResult, Usage
from cordin.runners.harness_mapping import map_harness_stream

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "harness"


def load(name: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text("utf-8"))["events"]
    return events


@pytest.mark.parametrize("model", ["nova-micro", "nova-2-lite"])
def test_text_stream(model: str) -> None:
    raw = load(f"text__{model}.json")
    events = list(map_harness_stream(raw))

    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    recorded = "".join(
        e["contentBlockDelta"]["delta"].get("text", "") for e in raw if "contentBlockDelta" in e
    )
    assert text == recorded
    assert text
    usage = [e for e in events if isinstance(e, Usage)]
    assert len(usage) == 1
    assert usage[0].input_tokens > 0
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)


def test_inline_tool_stream_yields_calls_results_and_answer() -> None:
    events = list(map_harness_stream(load("inline_tool__nova-2-lite.json")))

    calls = [e for e in events if isinstance(e, ToolCall)]
    results = [e for e in events if isinstance(e, ToolResult)]
    assert [(c.name, c.input) for c in calls] == [
        ("get_weather", {"city": "Seattle"}),
        ("get_weather", {"city": "Austin"}),
    ]
    assert [r.tool_use_id for r in results] == [c.tool_use_id for c in calls]
    assert results[0].preview == "Seattle: 18C, light rain"
    # The fixture spans two invocations (tool handoff, then answer): usage is summed.
    assert [e for e in events if isinstance(e, Usage)] == [
        Usage(input_tokens=941 + 1039, output_tokens=46 + 31)
    ]
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)


def test_handoff_only_stream_stops_with_tool_handoff() -> None:
    raw = load("inline_tool__nova-2-lite.json")
    first_invocation = raw[: next(i for i, e in enumerate(raw) if "metadata" in e) + 1]

    events = list(map_harness_stream(first_invocation))

    assert events[-1] == Done(stop_reason=StopReason.TOOL_HANDOFF)


def test_runtime_error_event_becomes_run_error() -> None:
    raw = [{"messageStart": {"role": "assistant"}}, {"runtimeClientError": {"message": "x"}}]

    events = list(map_harness_stream(raw))

    assert isinstance(events[-1], RunError)
    assert events[-1].code == "runtime_error"


def test_stream_without_stop_reason_is_an_error() -> None:
    events = list(map_harness_stream([{"messageStart": {"role": "assistant"}}]))

    assert isinstance(events[-1], RunError)
