"""Hosted time limits for runs and test cases (Task 15b, ADR-0017)."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest

from cordin.core.config import Settings
from cordin.domain.evaluation import EvalCase
from cordin.domain.runtime import OVERHEAD_SECONDS
from cordin.services.evaluation import CaseRunner
from cordin.services.runs import _within
from tests.support.agents import make_spec


@pytest.mark.parametrize(("own", "cap", "expected"), [(900, 840, 810), (300, 840, 300)])
def test_a_run_and_its_grace_end_within_the_cap(own: int, cap: int, expected: int) -> None:
    spec = make_spec()
    spec = spec.model_copy(
        update={"limits": spec.limits.model_copy(update={"timeout_seconds": own})}
    )

    capped = _within(spec, cap)

    assert capped.limits.timeout_seconds == expected
    assert capped.limits.timeout_seconds + OVERHEAD_SECONDS <= cap


def test_without_a_cap_the_agent_is_unchanged() -> None:
    spec = make_spec()

    assert _within(spec, None) is spec


class Hanging:
    """A run service whose second case never ends."""

    def __init__(self) -> None:
        self.closed: list[str] = []

    async def prepare_evaluation(self, *args: Any, **kwargs: Any) -> Any:
        return type("Prepared", (), {"run": type("R", (), {"id": "r"})(), "session_id": None})()

    async def stream(self, prepared: Any, message: str) -> AsyncGenerator[Any, None]:
        try:
            if message == "slow":
                await asyncio.sleep(60)
            return
            yield  # pragma: no cover - makes this a generator
        finally:
            self.closed.append(message)


class Records:
    def get(self, tenant_id: str, run_id: str) -> Any:
        return type("Run", (), {"cost_micro_usd": 1})()


def test_test_cases_stop_at_the_budget_and_the_slow_one_fails() -> None:
    runs = Hanging()
    cases = [
        EvalCase(name="quick", message="quick", not_contains=["x"]),
        EvalCase(name="slow", message="slow", not_contains=["x"]),
    ]
    version: Any = type("V", (), {"cases": cases})()
    deployment: Any = type("D", (), {"publisher": "p", "tenant_id": "t"})()
    runner = CaseRunner(runs, Records(), budget_seconds=0.3)  # type: ignore[arg-type]

    results = runner.run(deployment, version, lambda: None)

    assert [(r.name, r.passed, r.failures) for r in results] == [
        ("quick", True, []),
        ("slow", False, ["the test cases did not finish in time"]),
    ]
    assert sorted(runs.closed) == ["quick", "slow"]  # the slow run settled as well


def test_the_queue_needs_the_agentcore_builder() -> None:
    with pytest.raises(ValueError, match="job_queue_url"):
        Settings(job_queue_url="https://sqs.us-east-1.amazonaws.com/000000000000/jobs")
