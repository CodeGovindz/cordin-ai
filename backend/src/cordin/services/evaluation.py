"""Runs a version's test cases against its built deployment (Task 14, ADR-0015).

Each case is an ordinary run: budgeted, rate limited, charged to the publisher and
recorded. It uses the agent's real tools, with the machine token, so a case that calls a
write operation writes. Runs happen on the publish worker's thread.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Final

import anyio

from cordin.core.errors import AppError
from cordin.domain.evaluation import REPLY_PREVIEW_CHARS, CaseResult, EvalCase, check
from cordin.domain.lifecycle import AgentVersion, Deployment
from cordin.repositories.runs import RunRepository
from cordin.repositories.usage import RunStartRateError, TooManyActiveRunsError, UsageBusyError
from cordin.runners.events import RunError, TextDelta, ToolCall
from cordin.services.runs import PreparedRun, RunService, TokenProvider

logger = logging.getLogger("cordin.services.evaluation")

# Within the limit of two active runs per user.
_AT_ONCE: Final = 2
_HEARTBEAT_SECONDS: Final = 30
# How long one case waits for a free run slot or the per-minute start limit.
_MAX_WAIT_SECONDS: Final = 180


class CaseRunner:
    def __init__(
        self,
        runs: RunService,
        records: RunRepository,
        token: TokenProvider,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._runs = runs
        self._records = records
        self._token = token
        self._sleep = sleep

    def run(
        self, deployment: Deployment, version: AgentVersion, heartbeat: Callable[[], None]
    ) -> list[CaseResult]:
        """Results in the order of the version's cases. `heartbeat` raising stops the runs."""
        return asyncio.run(self._all(deployment, version, heartbeat))

    async def _all(
        self, deployment: Deployment, version: AgentVersion, heartbeat: Callable[[], None]
    ) -> list[CaseResult]:
        slots = asyncio.Semaphore(_AT_ONCE)

        async def one(case: EvalCase) -> CaseResult:
            async with slots:
                return await self._case(deployment, version, case)

        tasks = [asyncio.create_task(one(case)) for case in version.cases]
        while True:
            _, pending = await asyncio.wait(tasks, timeout=_HEARTBEAT_SECONDS)
            await anyio.to_thread.run_sync(heartbeat)
            if not pending:
                return [task.result() for task in tasks]

    async def _prepare(
        self, deployment: Deployment, version: AgentVersion, case: EvalCase
    ) -> PreparedRun:
        waited = 0
        while True:
            try:
                return await self._runs.prepare_evaluation(
                    deployment.publisher,
                    deployment,
                    version,
                    self._token,
                    score=case.expect is not None,
                )
            except (TooManyActiveRunsError, RunStartRateError, UsageBusyError) as exc:
                seconds = int(exc.headers.get("Retry-After", 5))
                waited += seconds
                if waited > _MAX_WAIT_SECONDS:
                    raise
                await self._sleep(seconds)

    async def _case(
        self, deployment: Deployment, version: AgentVersion, case: EvalCase
    ) -> CaseResult:
        try:
            prepared = await self._prepare(deployment, version, case)
        except AppError as exc:  # over budget, or the agent cannot be reached
            return CaseResult(
                name=case.name,
                passed=False,
                failures=[f"the case could not run: {exc.message}"],
                expect=case.expect,
            )
        said: list[str] = []
        tools: list[str] = []
        error: str | None = None
        async for event in self._runs.stream(prepared, case.message):
            if isinstance(event, TextDelta):
                said.append(event.text)
            elif isinstance(event, ToolCall):
                tools.append(event.name)
            elif isinstance(event, RunError):
                error = event.code
        answer = "".join(said)
        record = await anyio.to_thread.run_sync(
            self._records.get, deployment.tenant_id, prepared.run.id
        )
        failures = [f"the run failed ({error})"] if error else check(case, answer, tools)
        return CaseResult(
            name=case.name,
            passed=not failures,
            failures=failures,
            reply=answer[:REPLY_PREVIEW_CHARS],
            tools=tools,
            run_id=prepared.run.id,
            cost_micro_usd=record.cost_micro_usd,
            expect=case.expect,
            session_id=None if error else prepared.session_id,
        )
