"""Normalized run events. Every runner (local Strands, AgentCore Harness) emits these,
so the API, metering and storage never depend on which engine ran the agent.

A well-formed run is: zero or more text/tool events, then exactly one `usage`, then
exactly one terminal event (`done` or `error`).
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# Re-exported so runner modules import every event type from one place.
from cordin.domain.runs import StopReason as StopReason


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunStarted(_Event):
    type: Literal["run_started"] = "run_started"
    run_id: str
    agent_id: str
    agent_revision: int
    version: int | None = None  # set when a published version runs (invoke)


class TextDelta(_Event):
    type: Literal["text_delta"] = "text_delta"
    text: str


class ToolCall(_Event):
    type: Literal["tool_call"] = "tool_call"
    tool_use_id: str
    name: str
    input: dict[str, Any]


class ToolResult(_Event):
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    status: Literal["success", "error"]
    # A bounded preview for the test chat; full results stay inside the run.
    preview: str = Field(default="", max_length=500)


class ConsentRequired(_Event):
    """The member has not connected this account yet (Task 10b, R2b F15). Clients show
    a "Connect" button for `url`, an AgentCore authorize link; the link is never taken
    from model text. It is valid for 10 minutes, works only for the member who started
    the run (session binding on the Consent Portal), and is never stored or logged."""

    type: Literal["consent_required"] = "consent_required"
    tool_use_id: str
    connector: str  # catalog ID, e.g. "github"
    url: str


class Usage(_Event):
    type: Literal["usage"] = "usage"
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class Done(_Event):
    type: Literal["done"] = "done"
    stop_reason: StopReason


class RunError(_Event):
    type: Literal["error"] = "error"
    code: str
    message: str


RunEvent = Annotated[
    RunStarted | TextDelta | ToolCall | ToolResult | ConsentRequired | Usage | Done | RunError,
    Field(discriminator="type"),
]
TerminalEvent = Done | RunError


def preview(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
