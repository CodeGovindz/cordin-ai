"""The engine-neutral runner interface."""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Protocol

from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.runners.events import (
    ConsentRequired,
    Done,
    RunError,
    TextDelta,
    ToolCall,
    ToolResult,
    Usage,
)

RunnerEvent = TextDelta | ToolCall | ToolResult | ConsentRequired | Usage | Done | RunError


@dataclass
class UsageMeter:
    """The usage a run has reported so far, kept outside the event stream.

    When a client disconnects, the stream is closed at whatever event it is on and never
    reaches the final `Usage` event. The runner therefore also writes what it knows here,
    including from its cleanup code, and the caller reads it after the stream is closed.
    A model call that was still in flight has not reported its tokens, so after an early
    close these counts are a lower bound (ADR-0006).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    # Seconds of AgentCore Runtime session time, for runners that bill it (Task 8).
    runtime_seconds: float = 0.0

    def record(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def record_runtime(self, seconds: float) -> None:
        self.runtime_seconds = seconds


class Runner(Protocol):
    """Runs one agent turn and streams normalized events.

    Implementations must always finish with exactly one `Done` or `RunError`, preceded by
    one `Usage`, and must enforce `spec.limits` themselves. Failures are reported as
    `RunError` events, not exceptions, because the HTTP response is already streaming.
    They must keep `meter` up to date, also when the stream is closed early.
    """

    @property
    def name(self) -> str: ...

    @property
    def bills_runtime(self) -> bool:
        """True if runs also pay for AgentCore Runtime time, reported in the meter."""
        ...

    def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        """`history` is the earlier part of the conversation, oldest first."""
        ...
