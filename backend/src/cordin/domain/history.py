"""What a run said and did, kept for the person who ran it (Task 16, ADR-0018).

Kept only for agents that turn `record_runs` on, for 30 days. The limits keep one run's
text well under DynamoDB's 400 KB item size even if every character takes 4 bytes.
"""

from datetime import timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

RUN_TEXT_RETENTION: Final = timedelta(days=30)
MAX_ANSWER_CHARS: Final = 20_000
MAX_TOOL_CALLS: Final = 30
MAX_TOOL_TEXT_CHARS: Final = 500  # a tool's input, and its result

ToolStatus = Literal["success", "error", "consent_required", "no_result"]


class ToolUse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    input: str  # JSON, shortened
    status: ToolStatus = "no_result"
    result: str = ""  # shortened


class RunText(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str | None = None
    message: str
    answer: str
    tools: list[ToolUse] = []
    tool_calls_left_out: int = 0
    answer_cut: bool = False
