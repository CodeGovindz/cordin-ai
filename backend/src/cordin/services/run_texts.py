"""Collecting a run's text as it streams (ADR-0018)."""

import json

from cordin.domain.history import (
    MAX_ANSWER_CHARS,
    MAX_TOOL_CALLS,
    MAX_TOOL_TEXT_CHARS,
    RunText,
    ToolUse,
)
from cordin.runners.events import ConsentRequired, RunEvent, ToolCall, ToolResult, preview


class RunTextCollector:
    def __init__(self) -> None:
        self._tools: dict[str, ToolUse] = {}
        self._left_out = 0

    def see(self, event: RunEvent) -> None:
        if isinstance(event, ToolCall):
            if len(self._tools) >= MAX_TOOL_CALLS:
                self._left_out += 1
                return
            given = json.dumps(event.input, ensure_ascii=False, default=str)
            self._tools[event.tool_use_id] = ToolUse(
                name=event.name, input=preview(given, MAX_TOOL_TEXT_CHARS)
            )
        elif isinstance(event, ToolResult | ConsentRequired):
            call = self._tools.get(event.tool_use_id)
            if call is None:
                return
            if isinstance(event, ConsentRequired):
                self._tools[event.tool_use_id] = call.model_copy(
                    update={"status": "consent_required"}
                )
            elif call.status != "consent_required":
                self._tools[event.tool_use_id] = call.model_copy(
                    update={
                        "status": event.status,
                        "result": preview(event.preview, MAX_TOOL_TEXT_CHARS),
                    }
                )

    def text(self, message: str, answer: str, conversation_id: str | None) -> RunText:
        return RunText(
            conversation_id=conversation_id,
            message=message,
            answer=answer[:MAX_ANSWER_CHARS],
            tools=list(self._tools.values()),
            tool_calls_left_out=self._left_out,
            answer_cut=len(answer) > MAX_ANSWER_CHARS,
        )
