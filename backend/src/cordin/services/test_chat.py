"""Test chat: run a draft agent once and stream the events, recording a Run.

Storage calls are blocking boto3 calls, so they run in worker threads. The final
`finish` runs in a shielded cancel scope: Starlette cancels the response task when the
client disconnects, and AnyIO cancellation is level-triggered, so an unshielded await in
cleanup would be cancelled too and the run would stay "running" forever.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime

import anyio

from cordin.domain.agents import Agent
from cordin.domain.runs import Run, RunKind, RunStatus, new_run_id
from cordin.repositories.agents import AgentRepository
from cordin.repositories.runs import RunRepository
from cordin.runners.base import Runner
from cordin.runners.events import Done, RunError, RunEvent, RunStarted, Usage

logger = logging.getLogger("cordin.services.test_chat")


@dataclass(frozen=True, slots=True)
class PreparedRun:
    agent: Agent
    run: Run


class TestChatService:
    __test__ = False  # not a pytest test class, despite the name

    def __init__(self, agents: AgentRepository, runs: RunRepository, runner: Runner) -> None:
        self._agents = agents
        self._runs = runs
        self._runner = runner

    async def prepare(self, tenant_id: str, agent_id: str) -> PreparedRun:
        """Load the agent and record the run before streaming starts, so a missing agent
        is a normal 404 response rather than an error inside an open stream."""
        agent = await anyio.to_thread.run_sync(self._agents.get, tenant_id, agent_id)
        run = Run(
            id=new_run_id(),
            tenant_id=tenant_id,
            agent_id=agent.id,
            agent_revision=agent.revision,
            kind=RunKind.TEST_CHAT,
            runner=self._runner.name,
            status=RunStatus.RUNNING,
            started_at=datetime.now(UTC),
        )
        await anyio.to_thread.run_sync(self._runs.create, run)
        return PreparedRun(agent=agent, run=run)

    async def stream(self, prepared: PreparedRun, message: str) -> AsyncGenerator[RunEvent, None]:
        run = prepared.run
        usage = Usage(input_tokens=0, output_tokens=0)
        status = RunStatus.CANCELLED
        stop_reason: str | None = None
        error_code: str | None = None
        try:
            yield RunStarted(
                run_id=run.id, agent_id=run.agent_id, agent_revision=run.agent_revision
            )
            terminal_seen = False
            # aclosing: if the client disconnects, the runner (and its model call) is
            # closed right away, not whenever the garbage collector gets to it.
            async with aclosing(self._runner.run(prepared.agent.spec, message)) as events:
                async for event in events:
                    if isinstance(event, Usage):
                        usage = event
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
            with anyio.CancelScope(shield=True):
                await self._finish(run, status, usage, stop_reason, error_code)

    async def _finish(
        self,
        run: Run,
        status: RunStatus,
        usage: Usage,
        stop_reason: str | None,
        error_code: str | None,
    ) -> None:
        def write() -> None:
            self._runs.finish(
                run.tenant_id,
                run.id,
                status=status,
                ended_at=datetime.now(UTC),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                stop_reason=stop_reason,
                error_code=error_code,
            )

        try:
            await anyio.to_thread.run_sync(write)
        except Exception:
            # The stream is over and nothing can be sent to the client. Log loudly with
            # the run ID; the record stays "running" and is findable.
            logger.exception("failed to record run outcome", extra={"run_id": run.id})
