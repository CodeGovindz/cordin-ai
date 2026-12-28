"""Test cases and the evaluation gate (Task 14, ADR-0015).

An agent's test cases are copied into each version. When a version is built, they run
against it before it may go live. Exact checks decide whether a case passes. A case with
`expect` also gets a quality score from AgentCore Evaluations, which decides nothing.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_CASES: Final = 10
REPLY_PREVIEW_CHARS: Final = 500
# One AgentCore Evaluations score (GoalSuccessRate, about 1,200 input and 100 output
# tokens), us-east-1, 2026-12-28. Rounded up: the price list and the pricing page differ.
SCORE_MICRO_USD: Final = 2_000

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ToolName = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")
]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvalCase(_Frozen):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$")
    message: str = Field(min_length=1, max_length=4_000)
    contains: list[Text] = Field(default_factory=list, max_length=10)
    not_contains: list[Text] = Field(default_factory=list, max_length=10)
    # A connector operation is matched by its own name; built-in tools by theirs.
    tools_called: list[ToolName] = Field(default_factory=list, max_length=10)
    tools_not_called: list[ToolName] = Field(default_factory=list, max_length=10)
    expect: str | None = Field(
        default=None,
        min_length=1,
        max_length=1_000,
        description="What a good answer does, in a plain sentence. Scored, not enforced.",
    )

    @model_validator(mode="after")
    def _checks_something(self) -> Self:
        if not (
            self.contains
            or self.not_contains
            or self.tools_called
            or self.tools_not_called
            or self.expect
        ):
            raise ValueError("a test case needs a check or an expectation")
        return self


def unique_names(cases: Sequence[EvalCase]) -> None:
    names = [c.name.casefold() for c in cases]
    if len(names) != len(set(names)):
        raise ValueError("test case names must be unique")


def _called(expected: str, tools: Sequence[str]) -> bool:
    return any(t == expected or t.endswith(f"___{expected}") for t in tools)


def check(case: EvalCase, reply: str, tools: Sequence[str]) -> list[str]:
    """The exact checks a case's run did not meet."""
    answer = reply.casefold()
    failures = [
        f"the answer does not contain {t!r}" for t in case.contains if t.casefold() not in answer
    ]
    failures += [f"the answer contains {t!r}" for t in case.not_contains if t.casefold() in answer]
    failures += [f"{t} was not called" for t in case.tools_called if not _called(t, tools)]
    failures += [f"{t} was called" for t in case.tools_not_called if _called(t, tools)]
    return failures


class Score(_Frozen):
    value: float | None = None  # 0 to 1; None if it could not be scored
    label: str | None = None
    note: str | None = Field(default=None, max_length=300)


class CaseResult(_Frozen):
    name: str
    passed: bool
    failures: list[str] = Field(default_factory=list)
    reply: str = Field(default="", max_length=REPLY_PREVIEW_CHARS)
    tools: list[str] = Field(default_factory=list)
    run_id: str | None = None
    cost_micro_usd: int = 0
    expect: str | None = None
    session_id: str | None = None  # to find the run's telemetry; not shown
    score: Score | None = None


class Evaluation(_Frozen):
    deployment_id: str
    version: int
    passed: bool
    cases: list[CaseResult]
    started_at: datetime
    finished_at: datetime
    overridden_by: str | None = None
    override_reason: str | None = None
    overridden_at: datetime | None = None
