"""Exact checks, the case runner's waiting, and scoring from telemetry (Task 14)."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from cordin.domain.evaluation import EvalCase, check
from cordin.integrations.agentcore_evaluations import EVALUATOR, AgentCoreScorer
from cordin.repositories.usage import RunStartRateError
from cordin.services.evaluation import CaseRunner

SESSION = "cordin-" + "a" * 32
NOW = datetime(2026, 12, 28, tzinfo=UTC)


def case(**fields: Any) -> EvalCase:
    return EvalCase(name="c", message="m", **fields)


def test_checks_ignore_letter_case_and_the_gateway_prefix() -> None:
    wanted = case(
        contains=["MONDAY"], not_contains=["password"], tools_called=["fetch", "todo_write"]
    )
    assert check(wanted, "Open Monday.", ["r1___fetch", "todo_write"]) == []
    assert check(wanted, "The Password is x", ["r1___fetcher"]) == [
        "the answer does not contain 'MONDAY'",
        "the answer contains 'password'",
        "fetch was not called",
        "todo_write was not called",
    ]
    assert check(case(tools_not_called=["delete"]), "", ["r1___delete"]) == ["delete was called"]


@pytest.mark.parametrize("bad", [{}, {"contains": [" "]}, {"tools_called": ["a b"]}])
def test_a_case_must_check_something_sensible(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        case(**bad)


@pytest.mark.anyio
async def test_a_case_waits_for_the_start_limit_then_gives_up() -> None:
    waits: list[float] = []

    class Busy:
        def __init__(self, refusals: int) -> None:
            self.refusals = refusals

        async def prepare_evaluation(self, *args: Any, **kwargs: Any) -> str:
            if self.refusals:
                self.refusals -= 1
                raise RunStartRateError(40)
            return "prepared"

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def cases(refusals: int) -> Any:
        return CaseRunner(Busy(refusals), None, lambda: "t", sleep=sleep)  # type: ignore[arg-type]

    version: Any = None
    deployment: Any = type("D", (), {"publisher": "p"})()
    assert await cases(2)._prepare(deployment, version, case(contains=["x"])) == "prepared"
    assert waits == [40, 40]
    with pytest.raises(RunStartRateError):
        await cases(99)._prepare(deployment, version, case(contains=["x"]))
    assert sum(waits[2:]) <= 180


# ----------------------------------------------------------------- scoring


def span(name: str, span_id: str) -> dict[str, Any]:
    return {"name": name, "spanId": span_id}


class FakeLogs:
    """`arrivals[n]` is (spans, log records) on the n-th look."""

    def __init__(self, *arrivals: tuple[list[dict[str, Any]], list[dict[str, Any]]]) -> None:
        self.arrivals = list(arrivals)
        self.looks = 0
        self.queries: list[dict[str, Any]] = []

    def describe_log_groups(self, *, logGroupNamePrefix: str) -> dict[str, Any]:  # noqa: N803
        self.prefix = logGroupNamePrefix
        return {"logGroups": [{"logGroupName": logGroupNamePrefix + "abc-DEFAULT"}]}

    def start_query(self, **kwargs: Any) -> dict[str, Any]:
        self.queries.append(kwargs)
        return {"queryId": str(len(self.queries) - 1)}

    def get_query_results(self, *, queryId: str) -> dict[str, Any]:  # noqa: N803
        group = self.queries[int(queryId)]["logGroupName"]
        spans, events = self.arrivals[min(self.looks, len(self.arrivals) - 1)]
        if group == "aws/spans":
            self.looks += 1
        found = spans if group == "aws/spans" else events
        rows = [[{"field": "@message", "value": json.dumps(r)}] for r in found]
        return {"status": "Complete", "results": rows}


class FakeData:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.requests: list[dict[str, Any]] = []

    def evaluate(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return {"evaluationResults": [result]}


class Time:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def score(logs: FakeLogs, data: FakeData, session: str = SESSION, finished: datetime = NOW) -> Any:
    clock = Time()
    scorer = AgentCoreScorer(logs=logs, data=data, sleep=clock.sleep, now=clock)
    return scorer.score(
        "cordin_dev_x-AbCdE12345", session, "Declines.", NOW, finished, lambda: None
    )


AGENT_SPAN = span("invoke_agent Strands Agents", "s1")
TEXT = {"spanId": "s1", "body": {"input": "hi"}}


def test_scoring_waits_for_the_text_then_asserts_the_expectation() -> None:
    logs = FakeLogs(([], []), ([AGENT_SPAN], []), ([AGENT_SPAN], [TEXT]))
    data = FakeData({"value": 1, "label": "Yes"})
    found = score(logs, data)
    assert (found.value, found.label, found.note) == (1.0, "Yes", None)
    assert logs.prefix == "/aws/bedrock-agentcore/runtimes/harness_cordin_dev_x-"
    [request] = data.requests
    assert request["evaluatorId"] == EVALUATOR
    assert request["evaluationInput"]["sessionSpans"] == [AGENT_SPAN, TEXT]
    assert request["evaluationReferenceInputs"] == [
        {
            "context": {"spanContext": {"sessionId": SESSION}},
            "assertions": [{"text": "Declines."}],
        }
    ]
    assert all(SESSION in q["queryString"] for q in logs.queries)


def test_incomplete_telemetry_is_tried_again() -> None:
    logs = FakeLogs(([AGENT_SPAN], [TEXT]))
    data = FakeData({"errorCode": "LogEventMissingException"}, {"value": 0.0, "label": "No"})
    assert score(logs, data).value == 0.0


@pytest.mark.parametrize(
    ("logs", "data", "note"),
    [
        (FakeLogs(([AGENT_SPAN], [])), FakeData(), "the run's telemetry did not arrive in time"),
        (
            FakeLogs(([AGENT_SPAN], [TEXT])),
            FakeData({"errorCode": "ThrottlingException"}),
            "scoring failed (ThrottlingException)",
        ),
        (
            FakeLogs(([AGENT_SPAN], [TEXT])),
            FakeData(ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, "Evaluate")),
            "scoring failed (AccessDenied)",
        ),
    ],
)
def test_a_score_that_cannot_be_had_is_a_note(logs: FakeLogs, data: FakeData, note: str) -> None:
    found = score(logs, data)
    assert (found.value, found.note) == (None, note)


def test_the_wait_is_shared_by_the_cases_and_still_looks_once() -> None:
    long_ago = NOW - timedelta(minutes=10)
    missing = FakeLogs(([AGENT_SPAN], []))
    assert score(missing, FakeData(), finished=long_ago).note is not None
    assert missing.looks == 1
    there = FakeLogs(([AGENT_SPAN], [TEXT]))
    assert score(there, FakeData({"value": 1.0}), finished=long_ago).value == 1.0


def test_only_our_own_session_ids_reach_a_query() -> None:
    logs = FakeLogs(([], []))
    found = score(logs, FakeData(), session='x" or 1')
    assert found.note == "no session to score"
    assert logs.queries == []
