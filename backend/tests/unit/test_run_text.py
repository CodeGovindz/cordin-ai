"""Collecting a run's text: its limits and what tool events turn into (ADR-0018)."""

from cordin.domain.history import MAX_ANSWER_CHARS, MAX_TOOL_CALLS
from cordin.runners.events import ConsentRequired, ToolCall, ToolResult
from cordin.services.run_texts import RunTextCollector


def call(collector: RunTextCollector, tool_use_id: str) -> None:
    collector.see(ToolCall(tool_use_id=tool_use_id, name="lookup", input={"q": "नमस्ते"}))


def test_tool_calls_are_kept_in_order_with_how_they_ended() -> None:
    collector = RunTextCollector()
    for tool_use_id in ("a", "b", "c"):
        call(collector, tool_use_id)
    collector.see(ToolResult(tool_use_id="b", status="error", preview="no such ticket"))
    collector.see(ConsentRequired(tool_use_id="c", connector="github", url="https://x.example"))
    collector.see(ToolResult(tool_use_id="c", status="error", preview="connect first"))
    collector.see(ToolResult(tool_use_id="unknown", status="success", preview="ignored"))

    tools = collector.text("m", "a", None).tools

    assert [(t.status, t.result) for t in tools] == [
        ("no_result", ""),  # the run ended before it answered
        ("error", "no such ticket"),
        ("consent_required", ""),
    ]
    assert tools[0].input == '{"q": "नमस्ते"}'


def test_a_run_with_very_much_to_say_is_cut_to_the_limits() -> None:
    collector = RunTextCollector()
    for number in range(MAX_TOOL_CALLS + 3):
        call(collector, str(number))

    text = collector.text("m", "x" * (MAX_ANSWER_CHARS + 1), None)

    assert (len(text.tools), text.tool_calls_left_out) == (MAX_TOOL_CALLS, 3)
    assert (len(text.answer), text.answer_cut) == (MAX_ANSWER_CHARS, True)


def test_the_largest_text_fits_in_one_item() -> None:
    collector = RunTextCollector()
    wide = "\U0001f600"  # four bytes
    for number in range(MAX_TOOL_CALLS):
        collector.see(ToolCall(tool_use_id=str(number), name="t" * 64, input={"q": wide * 900}))
        collector.see(ToolResult(tool_use_id=str(number), status="success", preview=wide * 500))

    text = collector.text(wide * 10_000, wide * MAX_ANSWER_CHARS, None)

    assert len(text.model_dump_json().encode()) < 390 * 1024
