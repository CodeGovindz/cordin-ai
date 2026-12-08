"""The engine-neutral runner interface."""

from collections.abc import AsyncGenerator
from typing import Protocol

from cordin.domain.agents import AgentSpec
from cordin.runners.events import Done, RunError, TextDelta, ToolCall, ToolResult, Usage

RunnerEvent = TextDelta | ToolCall | ToolResult | Usage | Done | RunError


class Runner(Protocol):
    """Runs one agent turn and streams normalized events.

    Implementations must always finish with exactly one `Done` or `RunError`, preceded by
    one `Usage`, and must enforce `spec.limits` themselves. Failures are reported as
    `RunError` events, not exceptions, because the HTTP response is already streaming.
    """

    @property
    def name(self) -> str: ...

    def run(self, spec: AgentSpec, message: str) -> AsyncGenerator[RunnerEvent, None]: ...
