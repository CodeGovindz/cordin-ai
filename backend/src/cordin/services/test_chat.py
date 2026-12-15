"""Test chat: run a draft agent once and stream the events, recording a Run.

Every run is budget-checked before it starts (ADR-0006): `prepare` reserves the run's
worst-case cost and a run slot, and refuses the run (429) if a budget or limit would be
exceeded. When the run ends, the reservation is replaced by the cost of the usage the
runner reported. A run that ended without reporting usage (the client disconnected, or
the runner broke its contract) is charged its full reservation, marked as estimated:
the model call in flight was billed, but its tokens are unknown.

Storage calls are blocking boto3 calls, so they run in worker threads. The final
`finish` runs in a shielded cancel scope: Starlette cancels the response task when the
client disconnects, and AnyIO cancellation is level-triggered, so an unshielded await in
cleanup would be cancelled too and the run would stay "running" forever.
"""

import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import anyio

from cordin.domain.agents import Agent
from cordin.domain.models import ModelCapability, find_capability
from cordin.domain.runs import Run, RunKind, RunStatus, new_run_id
from cordin.domain.usage import LEASE_GRACE, Reservation, UsageLimits, month_of
from cordin.repositories.agents import AgentRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.usage import UsageRepository
from cordin.runners.base import Runner, UsageMeter
from cordin.runners.events import Done, RunError, RunEvent, RunStarted, Usage

logger = logging.getLogger("cordin.services.test_chat")

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class PreparedRun:
    agent: Agent
    run: Run
    reservation: Reservation
    model: ModelCapability

    @property
    def reservation_micro_usd(self) -> int:
        return self.reservation.amount_micro_usd


@dataclass(frozen=True, slots=True)
class _Outcome:
    status: RunStatus
    input_tokens: int
    output_tokens: int
    cost_micro_usd: int
    usage_estimated: bool
    stop_reason: str | None
    error_code: str | None


class TestChatService:
    __test__ = False  # not a pytest test class, despite the name

    def __init__(
        self,
        agents: AgentRepository,
        runs: RunRepository,
        runner: Runner,
        usage: UsageRepository,
        limits: UsageLimits,
        clock: Clock = _utc_now,
    ) -> None:
        self._agents = agents
        self._runs = runs
        self._runner = runner
        self._usage = usage
        self._limits = limits
        self._clock = clock

    async def prepare(self, tenant_id: str, user_sub: str, agent_id: str) -> PreparedRun:
        """Load the agent, reserve budget and record the run before streaming starts, so
        a missing agent or an exceeded budget is a normal error response rather than an
        error inside an open stream."""
        agent = await anyio.to_thread.run_sync(self._agents.get, tenant_id, agent_id)
        model = find_capability(agent.spec.model.provider, agent.spec.model.model_id)
        if model is None:
            # AgentSpec validation admits only registry models, so this is a bug.
            raise LookupError(f"no capability entry for {agent.spec.model.model_id}")
        started = self._clock()
        run_id = new_run_id()
        reservation = Reservation(
            run_id=run_id,
            month=month_of(started),
            tenant_id=tenant_id,
            user_sub=user_sub,
            amount_micro_usd=model.worst_case_micro_usd(agent.spec.limits.max_tokens_per_run),
            expires_at=started + timedelta(seconds=agent.spec.limits.timeout_seconds) + LEASE_GRACE,
        )
        await anyio.to_thread.run_sync(self._usage.acquire, reservation, self._limits, started)
        run = Run(
            id=run_id,
            tenant_id=tenant_id,
            agent_id=agent.id,
            agent_revision=agent.revision,
            kind=RunKind.TEST_CHAT,
            runner=self._runner.name,
            status=RunStatus.RUNNING,
            started_at=started,
            started_by=user_sub,
        )
        try:
            await anyio.to_thread.run_sync(self._runs.create, run)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self._release(reservation)
            raise
        return PreparedRun(agent=agent, run=run, reservation=reservation, model=model)

    async def stream(self, prepared: PreparedRun, message: str) -> AsyncGenerator[RunEvent, None]:
        run = prepared.run
        meter = UsageMeter()
        reported: Usage | None = None
        status = RunStatus.CANCELLED
        stop_reason: str | None = None
        error_code: str | None = None
        terminal_seen = False
        try:
            yield RunStarted(
                run_id=run.id, agent_id=run.agent_id, agent_revision=run.agent_revision
            )
            # aclosing: if the client disconnects, the runner (and its model call) is
            # closed right away, not whenever the garbage collector gets to it.
            async with aclosing(self._runner.run(prepared.agent.spec, message, meter)) as events:
                async for event in events:
                    if isinstance(event, Usage):
                        reported = event
                    elif isinstance(event, Done):
                        status, stop_reason, terminal_seen = (
                            RunStatus.SUCCEEDED,
                            event.stop_reason.value,
                            True,
                        )
                    elif isinstance(event, RunError):
                        status, error_code, terminal_seen = RunStatus.FAILED, event.code, True
                    yield event
                    if terminal_seen:
                        break
            if not terminal_seen:
                logger.error("runner ended without a terminal event", extra={"run_id": run.id})
                status, error_code = RunStatus.FAILED, "internal_error"
                yield RunError(code="internal_error", message="The run ended unexpectedly.")
        finally:
            # Usage counts as reported only if the run ended properly; otherwise the
            # runner's meter holds what it knew when the stream was closed.
            if terminal_seen and reported is not None:
                tokens, estimated = (reported.input_tokens, reported.output_tokens), False
                cost = prepared.model.cost_micro_usd(*tokens)
            else:
                tokens, estimated = (meter.input_tokens, meter.output_tokens), True
                cost = max(prepared.model.cost_micro_usd(*tokens), prepared.reservation_micro_usd)
            outcome = _Outcome(
                status=status,
                input_tokens=tokens[0],
                output_tokens=tokens[1],
                cost_micro_usd=cost,
                usage_estimated=estimated,
                stop_reason=stop_reason,
                error_code=error_code,
            )
            with anyio.CancelScope(shield=True):
                await self._finish(prepared, outcome)

    async def _finish(self, prepared: PreparedRun, outcome: _Outcome) -> None:
        run = prepared.run

        def settle() -> None:
            self._usage.settle(
                prepared.reservation,
                cost_micro_usd=outcome.cost_micro_usd,
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
            )

        def record() -> None:
            self._runs.finish(
                run.tenant_id,
                run.id,
                status=outcome.status,
                ended_at=self._clock(),
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
                cost_micro_usd=outcome.cost_micro_usd,
                usage_estimated=outcome.usage_estimated,
                stop_reason=outcome.stop_reason,
                error_code=outcome.error_code,
            )

        # The stream is over and nothing can be sent to the client, so failures are
        # logged loudly with the run ID. An unsettled reservation expires on its own
        # (budget is then under-counted by this run); an unrecorded run stays "running".
        try:
            await anyio.to_thread.run_sync(settle)
        except Exception:
            logger.exception("failed to settle run usage", extra={"run_id": run.id})
        try:
            await anyio.to_thread.run_sync(record)
        except Exception:
            logger.exception("failed to record run outcome", extra={"run_id": run.id})

    async def _release(self, reservation: Reservation) -> None:
        def release() -> None:
            self._usage.settle(
                reservation, cost_micro_usd=0, input_tokens=0, output_tokens=0, count_run=False
            )

        try:
            await anyio.to_thread.run_sync(release)
        except Exception:
            logger.exception(
                "failed to release a reservation", extra={"run_id": reservation.run_id}
            )
