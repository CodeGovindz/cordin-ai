"""Runs an agent in-process with Strands Agents. Used for test chat and development.

Limits map onto Strands' own request limits: `turns` (one model call plus its tools) for
max_iterations and `total_tokens` for max_tokens_per_run, both checked by Strands at turn
boundaries. The wall-clock limit is ours: on timeout we set Strands' `cancel_signal`,
which also stops an in-flight model stream.
"""

import asyncio
import contextlib
import logging
import threading
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from typing import Any, Final, cast

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from strands import Agent, ModelRetryStrategy
from strands.models import BedrockModel, Model
from strands.types.agent import Limits
from strands.types.exceptions import MaxTokensReachedException, ModelThrottledException

from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.models import ModelRef
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import (
    Done,
    RunError,
    StopReason,
    TextDelta,
    ToolCall,
    ToolResult,
    Usage,
    preview,
)

logger = logging.getLogger("cordin.runners.local_strands")

STOP_REASONS: Final[dict[str, StopReason]] = {
    "end_turn": StopReason.END_TURN,
    "stop_sequence": StopReason.END_TURN,
    "max_tokens": StopReason.MAX_TOKENS,
    "limit_turns": StopReason.MAX_ITERATIONS,
    "limit_total_tokens": StopReason.TOKEN_BUDGET,
    "limit_output_tokens": StopReason.TOKEN_BUDGET,
    "cancelled": StopReason.CANCELLED,
    "content_filtered": StopReason.CONTENT_FILTERED,
    "guardrail_intervened": StopReason.CONTENT_FILTERED,
}

ModelFactory = Callable[[ModelRef], Model]


def default_retry_strategy() -> ModelRetryStrategy:
    """Bounded retries for throttling: 3 attempts, waits of 1 s then 2 s (cap 4 s).

    Strands' default (6 attempts, waits up to 240 s) can outlast the run's own timeout;
    an explicit policy keeps retry time predictable and inside 	imeout_seconds.
    """
    return ModelRetryStrategy(max_attempts=3, initial_delay=1, max_delay=4)


def bedrock_model_factory(region: str) -> ModelFactory:
    def build(ref: ModelRef) -> Model:
        if ref.provider != "bedrock":
            # The registry only admits Bedrock models today; fail loudly if that changes
            # without a matching provider here.
            raise NotImplementedError(f"local runner has no {ref.provider} provider yet")
        params: dict[str, Any] = {"model_id": ref.model_id, "max_tokens": ref.inference.max_tokens}
        if ref.inference.temperature is not None:
            params["temperature"] = ref.inference.temperature
        if ref.inference.top_p is not None:
            params["top_p"] = ref.inference.top_p
        return BedrockModel(
            boto_session=boto3.session.Session(region_name=region),
            boto_client_config=Config(retries={"max_attempts": 3, "mode": "adaptive"}),
            **params,
        )

    return build


def strands_limits(spec: AgentSpec) -> Limits:
    return {"turns": spec.limits.max_iterations, "total_tokens": spec.limits.max_tokens_per_run}


def map_strands_event(event: dict[str, Any]) -> Iterator[RunnerEvent]:
    """Translate one Strands stream event. Pure, so it is tested without a model."""
    if "data" in event and not event.get("reasoning"):
        if text := event["data"]:
            yield TextDelta(text=text)
    elif "message" in event:
        message = event["message"]
        for block in message.get("content", []):
            if message.get("role") == "assistant" and "toolUse" in block:
                use = block["toolUse"]
                yield ToolCall(tool_use_id=use["toolUseId"], name=use["name"], input=use["input"])
            elif message.get("role") == "user" and "toolResult" in block:
                result = block["toolResult"]
                text = " ".join(c["text"] for c in result.get("content", []) if "text" in c)
                yield ToolResult(
                    tool_use_id=result["toolUseId"],
                    status="error" if result.get("status") == "error" else "success",
                    preview=preview(text),
                )
    elif "result" in event:
        result = event["result"]
        usage = result.metrics.accumulated_usage
        yield Usage(input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
        raw = str(result.stop_reason)
        reason = STOP_REASONS.get(raw, StopReason.OTHER)
        if reason is StopReason.OTHER:
            logger.warning("unmapped strands stop reason", extra={"stop_reason": raw})
        yield Done(stop_reason=reason)
    # orce_stop is not mapped here. Strands emits it just before re-raising the
    # exception that stopped the loop, so the exception decides the error code (see
    # LocalStrandsRunner.run). Treating it as terminal would hide the real cause.


def error_event(exc: BaseException) -> RunError:
    """Classify a failure for the client. Details go to the log, not the response."""
    if isinstance(exc, ModelThrottledException):
        return RunError(code="throttled", message="The model is busy. Try again shortly.")
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "ThrottlingException":
            return RunError(code="throttled", message="The model is busy. Try again shortly.")
        if code == "AccessDeniedException":
            return RunError(code="model_access_denied", message="The model is not available.")
    if isinstance(exc, BotoCoreError):
        return RunError(code="model_unreachable", message="The model could not be reached.")
    return RunError(code="internal_error", message="The run failed unexpectedly.")


class LocalStrandsRunner:
    def __init__(
        self,
        model_factory: ModelFactory,
        retry_strategy: Callable[[], ModelRetryStrategy | None] = default_retry_strategy,
    ) -> None:
        self._model_factory = model_factory
        self._retry_strategy = retry_strategy

    @property
    def name(self) -> str:
        return "local_strands"

    @property
    def bills_runtime(self) -> bool:
        return False  # runs in this process; only model tokens cost money

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        agent = Agent(
            model=self._model_factory(spec.model),
            system_prompt=spec.instructions,
            tools=[],
            messages=[
                {"role": role, "content": [{"text": text}]}  # type: ignore[typeddict-item]
                for e in history
                for role, text in (("user", e.user), ("assistant", e.assistant))
            ],
            callback_handler=None,
            retry_strategy=self._retry_strategy(),
        )
        cancel = threading.Event()
        stream = cast(
            AsyncGenerator[dict[str, Any], None],
            agent.stream_async(message, limits=strands_limits(spec), cancel_signal=cancel),
        )
        usage_seen = False
        terminal_seen = False
        force_stopped = False
        try:
            async with asyncio.timeout(spec.limits.timeout_seconds):
                async for raw in stream:
                    if raw.get("force_stop"):
                        force_stopped = True
                        logger.warning(
                            "strands force-stopped",
                            extra={"reason": str(raw.get("force_stop_reason"))},
                        )
                    for event in map_strands_event(raw):
                        if isinstance(event, Usage):
                            usage_seen = True
                        if isinstance(event, Done | RunError):
                            terminal_seen = True
                        yield event
                        if isinstance(event, RunError):
                            return
        except MaxTokensReachedException:
            # Strands raises when one response hits its output cap. The text up to the cap
            # was already streamed; this is a stop reason, not a failure.
            usage = agent.event_loop_metrics.accumulated_usage
            yield Usage(input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
            yield Done(stop_reason=StopReason.MAX_TOKENS)
            return
        except TimeoutError:
            cancel.set()
            usage = agent.event_loop_metrics.accumulated_usage
            yield Usage(input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
            yield Done(stop_reason=StopReason.TIMEOUT)
            return
        except Exception as exc:
            cancel.set()
            logger.warning("local run failed", exc_info=exc)
            if not usage_seen:
                usage = agent.event_loop_metrics.accumulated_usage
                yield Usage(input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
            yield error_event(exc)
            return
        finally:
            cancel.set()
            with contextlib.suppress(Exception):
                await stream.aclose()
            # Also runs when the caller closes this generator early (client disconnect),
            # when no Usage event can be delivered any more.
            usage = agent.event_loop_metrics.accumulated_usage
            meter.record(usage["inputTokens"], usage["outputTokens"])
        if not terminal_seen:
            # Strands always ends with a result event; reaching here means it did not.
            logger.error(
                "strands stream ended without a result event",
                extra={"force_stopped": force_stopped},
            )
            if not usage_seen:
                usage = agent.event_loop_metrics.accumulated_usage
                yield Usage(input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
            code = "agent_stopped" if force_stopped else "internal_error"
            yield RunError(code=code, message="The run ended unexpectedly.")
