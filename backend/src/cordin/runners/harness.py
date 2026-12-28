"""Runs a published agent on its AgentCore Harness endpoint (Task 8).

- The request names only the harness, endpoint, session and message. Tools, model,
  instructions, skills and limits all come from the harness version the compiler built;
  per-invocation overrides could widen an agent's tools (R3 F24, ADR-0004), so none are
  ever sent.
- Every run gets a fresh session ID generated here. Clients can never supply one, so a
  session cannot be replayed or joined (Task 8 decision; multi-turn sessions, and their
  ownership records, arrive with Task 13).
- When the run ends, however it ends, the session is stopped, so no idle microVM time
  is billed afterwards (ADR-0006). The one exception is a test case that will be
  scored: its session idles out, so that the message text is kept (ADR-0015).
- Only agents with per-user connectors get a member's token; it is fetched just before
  the call, because an expired token makes the harness return 500 (R2b F16). Every
  other harness is called with the backend's AWS sign-in (ADR-0016).

The boto3 event stream blocks, so each read runs in a worker thread. A client that
disconnects closes this generator; the cleanup then closes the HTTP stream, which ends
the abandoned read, and stops the session.
"""

import logging
import secrets
import time
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Final

import anyio
from botocore.exceptions import BotoCoreError, ClientError

from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.runtime import OVERHEAD_SECONDS
from cordin.integrations.agentcore import BearerClientFactory
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, StopReason, Usage
from cordin.runners.harness_mapping import map_harness_stream

logger = logging.getLogger("cordin.runners.harness")

_END: Final = object()
_AUTH_CODES: Final = frozenset(
    {"AccessDeniedException", "UnauthorizedException", "UnrecognizedClientException"}
)
_THROTTLE_CODES: Final = frozenset({"ThrottlingException", "ServiceQuotaExceededException"})


class TokenUnavailableError(Exception):
    """No bearer token could be obtained (Cognito down, session refresh refused)."""


TokenSource = Callable[[], str]  # blocking; may refresh a token


@dataclass(frozen=True, slots=True)
class HarnessTarget:
    """Where a deployment runs (from its manifest, Task 9)."""

    harness_arn: str
    # The harness endpoint: DEFAULT, on the deployment's own harness.
    endpoint: str


def new_session_id() -> str:
    return f"cordin-{secrets.token_hex(16)}"  # 39 characters; the API needs 33-100


def invoke_request(
    target: HarnessTarget,
    session_id: str,
    message: str,
    history: Sequence[Exchange] = (),
) -> dict[str, Any]:
    """The complete InvokeHarness request. Tested field by field: nothing else is sent."""
    return {
        "harnessArn": target.harness_arn,
        "qualifier": target.endpoint,
        "runtimeSessionId": session_id,
        "messages": [
            *(
                {"role": role, "content": [{"text": text}]}
                for e in history
                for role, text in (("user", e.user), ("assistant", e.assistant))
            ),
            {"role": "user", "content": [{"text": message}]},
        ],
    }


def error_for(exc: BaseException) -> RunError:
    """Classify a failure for the client. Details go to the log, not the response."""
    if isinstance(exc, TokenUnavailableError):
        return RunError(code="runtime_auth_failed", message="The agent could not be reached.")
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _AUTH_CODES:
            return RunError(code="runtime_auth_failed", message="The agent could not be reached.")
        if code in _THROTTLE_CODES:
            return RunError(code="throttled", message="The agent is busy. Try again shortly.")
        if code == "ResourceNotFoundException":
            return RunError(
                code="deployment_unavailable", message="This version of the agent is unavailable."
            )
    if isinstance(exc, BotoCoreError):
        return RunError(code="runtime_unreachable", message="The agent could not be reached.")
    return RunError(code="runtime_error", message="The agent runtime reported an error.")


class HarnessRunner:
    """One runner per run: it holds that run's target and token source."""

    name = "agentcore_harness"
    bills_runtime = True

    def __init__(
        self,
        target: HarnessTarget,
        token: TokenSource | None,
        clients: BearerClientFactory,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        grace_seconds: float = OVERHEAD_SECONDS,
        portal_url: str | None = None,
    ) -> None:
        self._target = target
        self._portal_url = portal_url  # where consent requests send the member
        self._token = token
        self._clients = clients
        self._monotonic = monotonic
        self._grace = grace_seconds
        self.session_id = new_session_id()
        self._stop = True

    def keep_session(self) -> str:
        """Leave the session to its idle timeout (60 s) and return its ID. Stopping it at
        once usually loses the message text from its telemetry, which scoring needs
        (Task 14 F107)."""
        self._stop = False
        return self.session_id

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        started = self._monotonic()
        client: Any = None
        stream: Any = None
        try:
            try:
                token = None if self._token is None else await anyio.to_thread.run_sync(self._token)
                client = self._clients(token)
                request = invoke_request(self._target, self.session_id, message, history)
                response = await anyio.to_thread.run_sync(lambda: client.invoke_harness(**request))
            except (TokenUnavailableError, ClientError, BotoCoreError) as exc:
                logger.warning("harness invoke failed", exc_info=exc)
                yield Usage(input_tokens=0, output_tokens=0)
                yield error_for(exc)
                return
            stream = response["stream"]
            mapped: Iterator[RunnerEvent] = map_harness_stream(
                stream, on_usage=meter.record, portal_url=self._portal_url
            )
            # The harness enforces the version's own timeout; this guard only covers a
            # stream that stops sending without ending. The timeout wraps each read,
            # never a `yield`, so it cannot fire while the consumer's code runs.
            deadline = anyio.current_time() + spec.limits.timeout_seconds + self._grace
            while True:
                event: Any = _END
                failure: BaseException | None = None
                with anyio.move_on_after(deadline - anyio.current_time()) as guard:
                    try:
                        event = await anyio.to_thread.run_sync(
                            next, mapped, _END, abandon_on_cancel=True
                        )
                    except (ClientError, BotoCoreError) as exc:
                        failure = exc
                if guard.cancelled_caught:
                    logger.warning("harness stream went quiet", extra={"session": self.session_id})
                    yield Usage(input_tokens=meter.input_tokens, output_tokens=meter.output_tokens)
                    yield Done(stop_reason=StopReason.TIMEOUT)
                    return
                if failure is not None:
                    logger.warning("harness stream failed", exc_info=failure)
                    yield Usage(input_tokens=meter.input_tokens, output_tokens=meter.output_tokens)
                    yield error_for(failure)
                    return
                if event is _END:
                    return  # map_harness_stream always ends with Done or RunError first
                yield event
                if isinstance(event, Done | RunError):
                    return
        finally:
            with anyio.CancelScope(shield=True):
                await self._cleanup(client, stream)
                meter.record_runtime(self._monotonic() - started)

    async def _cleanup(self, client: Any, stream: Any) -> None:
        if stream is not None:
            try:
                stream.close()  # ends a read that a cancelled step left behind
            except Exception:
                logger.debug("closing the harness stream failed", exc_info=True)
        if client is None or not self._stop:
            return

        def stop() -> None:
            try:
                client.stop_runtime_session(
                    # The harness ARN, not its runtime: StopRuntimeSession refuses the
                    # runtime ARN of a harness-managed runtime (Task 8 live test).
                    agentRuntimeArn=self._target.harness_arn,
                    runtimeSessionId=self.session_id,
                    qualifier=self._target.endpoint,
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                    raise

        try:
            await anyio.to_thread.run_sync(stop)
        except Exception:
            # The session then ends at its idle timeout (60 s); cost is a little higher.
            logger.warning("could not stop the harness session", exc_info=True)
