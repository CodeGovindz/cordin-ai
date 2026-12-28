"""HarnessRunner against a fake bearer client, replaying streams recorded in R1."""

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from cordin.domain.agents import AgentLimits, AgentSpec
from cordin.domain.runtime import runtime_cost_micro_usd, worst_case_runtime_micro_usd
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import ConsentRequired, Done, RunError, StopReason, TextDelta, Usage
from cordin.runners.harness import (
    HarnessRunner,
    HarnessTarget,
    TokenUnavailableError,
    invoke_request,
)
from tests.support.agents import make_spec

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "harness"
TARGET = HarnessTarget(
    harness_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/agent-abc",
    endpoint="live",
)


def recorded(name: str = "text__nova-2-lite.json") -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text("utf-8"))["events"]
    return events


class FakeStream:
    def __init__(self, events: Iterator[dict[str, Any]]) -> None:
        self._events = events
        self.closed = threading.Event()

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return self._events

    def close(self) -> None:
        self.closed.set()


class FakeClient:
    def __init__(self, stream: FakeStream | None = None, invoke_error: Exception | None = None):
        self.stream = stream
        self.invoke_error = invoke_error
        self.invocations: list[dict[str, Any]] = []
        self.stops: list[dict[str, Any]] = []
        self.stop_error: Exception | None = None

    def invoke_harness(self, **kwargs: Any) -> dict[str, Any]:
        self.invocations.append(kwargs)
        if self.invoke_error is not None:
            raise self.invoke_error
        return {"stream": self.stream}

    def stop_runtime_session(self, **kwargs: Any) -> dict[str, Any]:
        self.stops.append(kwargs)
        if self.stop_error is not None:
            raise self.stop_error
        return {}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        self.now += 2.5  # each read of the clock moves it on
        return self.now


def runner(
    client: FakeClient, *, token: Any = lambda: "user-token", grace: float = 30
) -> tuple[HarnessRunner, list[str]]:
    tokens_seen: list[str] = []

    def clients(token_value: str | None) -> FakeClient:
        tokens_seen.append(str(token_value))
        return client

    return HarnessRunner(
        TARGET, token, clients, monotonic=Clock(), grace_seconds=grace
    ), tokens_seen


async def collect(
    r: HarnessRunner, spec: AgentSpec | None = None
) -> tuple[list[RunnerEvent], UsageMeter]:
    meter = UsageMeter()
    events = [e async for e in r.run(spec or make_spec(), "What is a unit test?", meter)]
    return events, meter


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "InvokeHarness")


# ----------------------------------------------------------------- request shape


def test_the_request_has_exactly_four_fields() -> None:
    """ADR-0004: tools, allowedTools, model, systemPrompt, skills and the limit fields
    can all be overridden per call, and an override widened tool access in R3. Nothing
    but the target, session and message may ever be sent."""
    request = invoke_request(TARGET, "cordin-" + "a" * 32, "hi")

    assert request == {
        "harnessArn": TARGET.harness_arn,
        "qualifier": "live",
        "runtimeSessionId": "cordin-" + "a" * 32,
        "messages": [{"role": "user", "content": [{"text": "hi"}]}],
    }


@pytest.mark.anyio
async def test_a_run_sends_that_request_with_a_fresh_session() -> None:
    client = FakeClient(FakeStream(iter(recorded())))
    first, tokens = runner(client)
    second, _ = runner(client)

    await collect(first)

    [sent] = client.invocations
    assert sent == invoke_request(TARGET, first.session_id, "What is a unit test?")
    assert tokens == ["user-token"]
    assert first.session_id != second.session_id
    assert 33 <= len(first.session_id) <= 100


# ----------------------------------------------------------------- normal run


@pytest.mark.anyio
async def test_streams_mapped_events_meters_and_stops_the_session() -> None:
    stream = FakeStream(iter(recorded()))
    client = FakeClient(stream)
    r, _ = runner(client)

    events, meter = await collect(r)

    assert isinstance(events[0], TextDelta)
    usage = events[-2]
    assert isinstance(usage, Usage)
    assert usage.input_tokens > 0
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)
    assert (meter.input_tokens, meter.output_tokens) == (usage.input_tokens, usage.output_tokens)
    assert client.stops == [
        {
            "agentRuntimeArn": TARGET.harness_arn,
            "runtimeSessionId": r.session_id,
            "qualifier": "live",
        }
    ]
    assert stream.closed.is_set()
    assert meter.runtime_seconds == 2.5  # one clock step between start and cleanup


# ----------------------------------------------------------------- failures


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (client_error("AccessDeniedException"), "runtime_auth_failed"),
        (client_error("ThrottlingException"), "throttled"),
        (client_error("ResourceNotFoundException"), "deployment_unavailable"),
        (client_error("RuntimeClientError"), "runtime_error"),
        (EndpointConnectionError(endpoint_url="https://x"), "runtime_unreachable"),
    ],
)
async def test_invoke_failures_become_error_events(error: Exception, code: str) -> None:
    client = FakeClient(invoke_error=error)
    r, _ = runner(client)

    events, _ = await collect(r)

    assert events[0] == Usage(input_tokens=0, output_tokens=0)
    assert isinstance(events[1], RunError)
    assert events[1].code == code
    assert events[1].message != "x"
    assert len(client.stops) == 1  # the session may have started; stop it anyway


@pytest.mark.anyio
async def test_no_token_means_no_call() -> None:
    def no_token() -> str:
        raise TokenUnavailableError("refresh refused")

    client = FakeClient(FakeStream(iter(recorded())))
    r, tokens = runner(client, token=no_token)

    events, _ = await collect(r)

    assert isinstance(events[-1], RunError)
    assert events[-1].code == "runtime_auth_failed"
    assert (tokens, client.invocations, client.stops) == ([], [], [])


@pytest.mark.anyio
async def test_a_failing_stream_keeps_the_usage_seen_so_far() -> None:
    def broken() -> Iterator[dict[str, Any]]:
        yield {"messageStart": {"role": "assistant"}}
        yield {"metadata": {"usage": {"inputTokens": 40, "outputTokens": 3}}}
        raise client_error("InternalServerException")

    client = FakeClient(FakeStream(broken()))
    r, _ = runner(client)

    events, meter = await collect(r)

    assert events[-2] == Usage(input_tokens=40, output_tokens=3)
    assert isinstance(events[-1], RunError)
    assert events[-1].code == "runtime_error"
    assert (meter.input_tokens, meter.output_tokens) == (40, 3)


@pytest.mark.anyio
async def test_a_quiet_stream_times_out_and_is_closed() -> None:
    released = threading.Event()

    def quiet() -> Iterator[dict[str, Any]]:
        yield {"metadata": {"usage": {"inputTokens": 7, "outputTokens": 1}}}
        released.wait(5)  # blocks like a socket read until the stream is closed
        return

    stream = FakeStream(quiet())
    original_close = stream.close

    def close() -> None:
        original_close()
        released.set()

    stream.close = close  # type: ignore[method-assign]
    client = FakeClient(stream)
    r, _ = runner(client, grace=0)
    spec = make_spec().model_copy(
        update={
            "limits": AgentLimits.model_construct(
                max_iterations=5, max_tokens_per_run=5000, timeout_seconds=1
            )
        }
    )

    events, _ = await collect(r, spec)

    assert events[-2] == Usage(input_tokens=7, output_tokens=1)
    assert events[-1] == Done(stop_reason=StopReason.TIMEOUT)
    assert stream.closed.is_set()
    assert len(client.stops) == 1


@pytest.mark.anyio
async def test_without_a_token_source_the_client_uses_aws_sign_in() -> None:
    client = FakeClient(FakeStream(iter(recorded())))
    r, tokens_seen = runner(client, token=None)
    events, _ = await collect(r)
    assert tokens_seen == ["None"]
    assert isinstance(events[-1], Done)
    assert len(client.stops) == 1


@pytest.mark.anyio
async def test_a_kept_session_is_not_stopped() -> None:
    # Scoring needs the run's message text, which stopping at once loses (Task 14 F107).
    stream = FakeStream(iter(recorded()))
    client = FakeClient(stream)
    r, _ = runner(client)
    session_id = r.keep_session()
    await collect(r)
    assert client.stops == []
    assert client.invocations[0]["runtimeSessionId"] == session_id
    assert stream.closed.is_set()


@pytest.mark.anyio
async def test_closing_early_still_closes_the_stream_and_stops_the_session() -> None:
    """A client disconnect: the caller closes the runner after the first event."""
    stream = FakeStream(iter(recorded()))
    client = FakeClient(stream)
    r, _ = runner(client)
    meter = UsageMeter()

    events = r.run(make_spec(), "hi", meter)
    assert isinstance(await anext(events), TextDelta)
    await events.aclose()

    assert stream.closed.is_set()
    assert len(client.stops) == 1
    assert meter.runtime_seconds > 0


@pytest.mark.anyio
async def test_stopping_an_ended_session_is_fine_and_other_stop_errors_are_not_fatal() -> None:
    for error in (
        client_error("ResourceNotFoundException"),
        client_error("InternalServerException"),
    ):
        client = FakeClient(FakeStream(iter(recorded())))
        client.stop_error = error
        r, _ = runner(client)

        events, _ = await collect(r)

        assert events[-1] == Done(stop_reason=StopReason.END_TURN)


# ----------------------------------------------------------------- runtime pricing


def test_runtime_cost_estimate() -> None:
    # 2 vCPU x $0.1505 + 8 GB x $0.0199 = $0.4602 an hour = 127.83 micro-USD a second.
    assert runtime_cost_micro_usd(0) == 0
    assert runtime_cost_micro_usd(1) == 128
    assert runtime_cost_micro_usd(10) == 1279
    # Default agent: 300 s timeout + 30 s overhead.
    assert worst_case_runtime_micro_usd(300) == 42_185


# ----------------------------------------------------------------- consent


@pytest.mark.anyio
async def test_a_consent_request_sends_the_member_to_the_portal() -> None:
    portal = (
        "https://cordin-dev-user-tools.consent-portal.bedrock-agentcore.us-east-1.amazonaws.com"
    )
    link = (
        "https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/authorize"
        "?request_uri=urn%3Aietf%3Aparams%3Aoauth%3Arequest_uri%3Aabc&client_id=x"
    )
    result = 'MCP Elicitation required: [more info] with data [{"mode": "url", "url": "%s"}]'
    tool = {"toolUseId": "t1", "name": "githubv2___getAuthenticatedUser"}
    raw: list[dict[str, Any]] = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": tool}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"messageStart": {"role": "user"}},
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {"toolResult": {"toolUseId": "t1", "status": "success"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolResult": [{"text": result % link}]},
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 1, "outputTokens": 1}}},
    ]
    client = FakeClient(FakeStream(iter(raw)))
    r = HarnessRunner(TARGET, lambda: "t", lambda _: client, monotonic=Clock(), portal_url=portal)

    events, _ = await collect(r)

    [consent] = [e for e in events if isinstance(e, ConsentRequired)]
    assert (consent.connector, consent.url) == ("github", portal)
    assert all("request_uri" not in e.model_dump_json() for e in events)
