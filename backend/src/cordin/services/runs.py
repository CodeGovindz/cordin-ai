"""Run an agent once and stream the events, recording a Run: the draft (test chat) or
the live deployment's version (invoke).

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
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

import anyio

from cordin.core.errors import ConflictError, ServiceBusyError
from cordin.domain.agents import AgentSpec
from cordin.domain.builtins import CODE_INTERPRETER_TOOL_NAME, BuiltinTool
from cordin.domain.conversations import (
    MAX_FACT_CHARS,
    MAX_FACTS_PER_MESSAGE,
    MEMORY_LOOKUP_MICRO_USD,
    MEMORY_SAVE_MICRO_USD,
    Exchange,
    history_window,
    with_facts,
)
from cordin.domain.evaluation import SCORE_MICRO_USD
from cordin.domain.knowledge import KNOWLEDGE_OPERATION
from cordin.domain.lifecycle import AgentVersion, Deployment, DeploymentState
from cordin.domain.models import ModelCapability, find_capability
from cordin.domain.runs import Run, RunKind, RunStatus, new_run_id
from cordin.domain.runtime import (
    KNOWLEDGE_SEARCH_MICRO_USD,
    OVERHEAD_SECONDS,
    code_interpreter_call_micro_usd,
    code_interpreter_cost_micro_usd,
    runtime_cost_micro_usd,
    worst_case_runtime_micro_usd,
)
from cordin.domain.usage import LEASE_GRACE, Reservation, UsageLimits, month_of
from cordin.integrations.agentcore_memory import actor_id
from cordin.repositories.agents import AgentRepository
from cordin.repositories.conversations import (
    ConversationNotFoundError,
    ConversationRepository,
)
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.run_texts import RunTextRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.usage import UsageRepository
from cordin.runners.base import Runner, UsageMeter
from cordin.runners.events import (
    Done,
    RunError,
    RunEvent,
    RunStarted,
    TextDelta,
    ToolCall,
    Usage,
)
from cordin.runners.harness import HarnessTarget
from cordin.services.run_texts import RunTextCollector

logger = logging.getLogger("cordin.services.runs")

HARNESS_BUILDER = "agentcore_harness"  # Manifest.builder of AgentCoreBuilder

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


TokenProvider = Callable[[], str]  # blocking; raises an AppError if no token is available
HarnessRunnerFactory = Callable[[HarnessTarget, str | None], Runner]


def _worst_case_builtins_micro_usd(spec: AgentSpec, bills_runtime: bool) -> int:
    """Reserved for built-in tools that bill on their own: one Code Interpreter call per
    model step at most is assumed; a run that makes more is charged what it made."""
    if not bills_runtime or BuiltinTool.CODE_INTERPRETER not in spec.builtin_tools:
        return 0
    return spec.limits.max_iterations * code_interpreter_call_micro_usd()


def _knowledge_tools(version: AgentVersion) -> frozenset[str]:
    """The names of the version's knowledge searches, each charged per call."""
    return frozenset(
        f"{t.target_name}___{KNOWLEDGE_OPERATION}" for t in version.tools if t.knowledge
    )


class Memory(Protocol):
    """Long-term memory (integrations/agentcore_memory.py)."""

    def recall(self, actor: str, query: str) -> list[str]: ...

    def save(self, actor: str, session: str, user: str, assistant: str, at: datetime) -> None: ...


@runtime_checkable
class KeepsSession(Protocol):
    """A runner whose session can be left open, so its telemetry can be scored."""

    def keep_session(self) -> str: ...


def _input_estimate_micro_usd(
    model: ModelCapability,
    spec: AgentSpec,
    history: tuple[Exchange, ...],
    remembers: bool,
) -> int:
    """Reserved for what a conversation and memory add to the input of each model
    call (about 3 bytes a token), and for the memory calls themselves."""
    size = sum(e.size for e in history)
    if remembers:
        size += MAX_FACTS_PER_MESSAGE * MAX_FACT_CHARS
    extra = model.cost_micro_usd(size // 3, 0) * spec.limits.max_iterations
    return extra + (MEMORY_LOOKUP_MICRO_USD + MEMORY_SAVE_MICRO_USD if remembers else 0)


class AgentNotPublishedError(ConflictError):
    code = "agent_not_published"

    def __init__(self) -> None:
        super().__init__("This agent has no live deployment. Publish a version first.")


class UserToolsNeedMemberError(ConflictError):
    code = "user_tools_need_a_member"

    def __init__(self) -> None:
        super().__init__(
            "This agent's tools act as the member who runs it (for example their GitHub), "
            "so it cannot run with an API key. Invoke it signed in as a member."
        )


class DeploymentNotTestableError(ConflictError):
    code = "deployment_not_testable"

    def __init__(self) -> None:
        super().__init__("Only the candidate deployment, while it awaits approval, can be tested.")


class DeploymentUnavailableError(ServiceBusyError):
    code = "deployment_unavailable"

    def __init__(self) -> None:
        super().__init__("This agent's live version cannot run right now.")


@dataclass(frozen=True, slots=True)
class PreparedRun:
    spec: AgentSpec
    run: Run
    reservation: Reservation
    model: ModelCapability
    runner: Runner
    knowledge_tools: frozenset[str] = frozenset()
    conversation_id: str | None = None
    history: tuple[Exchange, ...] = ()
    memory_actor: str | None = None  # set when long-term memory applies
    extra_micro_usd: int = 0  # charged with the run: its quality score
    session_id: str | None = None  # set when the session is kept for scoring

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


def _within(spec: AgentSpec, cap_seconds: int | None) -> AgentSpec:
    """The agent with its time limit lowered so the run, and the grace the runner gives a
    quiet stream, end within `cap_seconds`."""
    if cap_seconds is None:
        return spec
    allowed = cap_seconds - OVERHEAD_SECONDS
    if spec.limits.timeout_seconds <= allowed:
        return spec
    limits = spec.limits.model_copy(update={"timeout_seconds": allowed})
    return spec.model_copy(update={"limits": limits})


class RunService:
    __test__ = False  # not a pytest test class, despite the name

    def __init__(
        self,
        agents: AgentRepository,
        lifecycle: LifecycleRepository,
        runs: RunRepository,
        runner: Runner,
        usage: UsageRepository,
        limits: UsageLimits,
        clock: Clock = _utc_now,
        harness_runners: HarnessRunnerFactory | None = None,
        *,
        conversations: ConversationRepository | None = None,
        memory: Memory | None = None,
        run_cap_seconds: int | None = None,
        reply_cap_seconds: int | None = None,
        texts: RunTextRepository | None = None,
    ) -> None:
        self._agents = agents
        self._lifecycle = lifecycle
        self._runs = runs
        self._runner = runner  # local: drafts, and versions published with LocalBuilder
        self._harness_runners = harness_runners
        self._usage = usage
        self._limits = limits
        self._clock = clock
        self._conversations = conversations
        self._memory = memory
        # Hosted only (ADR-0017): how long a run may take, streamed or in one reply.
        self._run_cap = run_cap_seconds
        self._reply_cap = reply_cap_seconds
        self._texts = texts

    async def prepare_test_chat(
        self,
        tenant_id: str,
        principal: str,
        agent_id: str,
        conversation_id: str | None = None,
    ) -> PreparedRun:
        """Run the draft as it is now."""
        agent = await anyio.to_thread.run_sync(self._agents.get, tenant_id, agent_id)
        return await self._prepare(
            tenant_id,
            principal,
            agent.id,
            agent.spec,
            agent.revision,
            RunKind.TEST_CHAT,
            self._runner,
            conversation_id=conversation_id,
        )

    async def prepare_invoke(
        self,
        tenant_id: str,
        principal: str,
        agent_id: str,
        token: TokenProvider | None,
        *,
        as_member: bool,
        conversation_id: str | None = None,
        one_reply: bool = False,
    ) -> PreparedRun:
        """Run the live deployment's version, on the runtime it was built for. The run
        stays on the deployment read here, even if the pointer moves while it runs
        (ADR-0002). `token` is called only for agents with per-user connectors, before
        anything is reserved, so an ended session is an ordinary error response."""

        def live() -> tuple[Deployment, AgentVersion, Runner]:
            pointer = self._lifecycle.pointer(tenant_id, agent_id)
            if pointer.live is None:
                self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
                raise AgentNotPublishedError()
            deployment = self._lifecycle.deployment(tenant_id, agent_id, pointer.live)
            version = self._lifecycle.version(tenant_id, agent_id, deployment.version)
            if version.uses_user_tools and not as_member:
                # A machine token has no member to act as, so the token exchange would
                # fail and end the run before the model starts (R2b F11; owner's choice).
                raise UserToolsNeedMemberError()
            return deployment, version, self._runner_for(deployment, token)

        deployment, version, runner = await anyio.to_thread.run_sync(live)
        return await self._prepare(
            tenant_id,
            principal,
            agent_id,
            version.spec,
            version.draft_revision,
            RunKind.INVOKE,
            runner,
            conversation_id=conversation_id,
            deployment_id=deployment.id,
            version=version.number,
            knowledge_tools=_knowledge_tools(version),
            cap_seconds=self._reply_cap if one_reply else None,
        )

    async def prepare_deployment_test(
        self,
        tenant_id: str,
        principal: str,
        agent_id: str,
        deployment_id: str,
        token: TokenProvider,
    ) -> PreparedRun:
        """Run a built deployment that awaits approval, with its real tools, so the
        approver can try what they approve (Task 10 decision 2): the candidate's own
        harness, which gets no other traffic until it is promoted."""

        def candidate() -> tuple[Deployment, AgentVersion, Runner]:
            self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
            deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
            pointer = self._lifecycle.pointer(tenant_id, agent_id)
            if (
                pointer.candidate != deployment.id
                or deployment.state is not DeploymentState.AWAITING_APPROVAL
            ):
                raise DeploymentNotTestableError()
            version = self._lifecycle.version(tenant_id, agent_id, deployment.version)
            return deployment, version, self._runner_for(deployment, token)

        deployment, version, runner = await anyio.to_thread.run_sync(candidate)
        return await self._prepare(
            tenant_id,
            principal,
            agent_id,
            version.spec,
            version.draft_revision,
            RunKind.DEPLOYMENT_TEST,
            runner,
            deployment_id=deployment.id,
            version=version.number,
            knowledge_tools=_knowledge_tools(version),
        )

    async def prepare_evaluation(
        self,
        principal: str,
        deployment: Deployment,
        version: AgentVersion,
        *,
        score: bool,
    ) -> PreparedRun:
        """Run one test case against a built deployment (Task 14), charged to the
        publisher. With `score`, the session is kept and the score's price reserved."""
        runner = await anyio.to_thread.run_sync(self._runner_for, deployment, None)
        session_id: str | None = None
        if score and isinstance(runner, KeepsSession):
            session_id = runner.keep_session()
        prepared = await self._prepare(
            deployment.tenant_id,
            principal,
            deployment.agent_id,
            version.spec,
            version.draft_revision,
            RunKind.EVALUATION,
            runner,
            deployment_id=deployment.id,
            version=version.number,
            knowledge_tools=_knowledge_tools(version),
            extra_micro_usd=SCORE_MICRO_USD if session_id else 0,
        )
        return replace(prepared, session_id=session_id)

    def _chats(self) -> ConversationRepository:
        if self._conversations is None:
            raise LookupError("this run service was built without conversations")
        return self._conversations

    def _runner_for(self, deployment: Deployment, token: TokenProvider | None) -> Runner:
        manifest = deployment.manifest
        if manifest is None or manifest.builder != HARNESS_BUILDER:
            return self._runner
        if manifest.harness_arn is None or manifest.endpoint is None:
            raise DeploymentUnavailableError()
        if self._harness_runners is None:
            raise DeploymentUnavailableError()
        target = HarnessTarget(harness_arn=manifest.harness_arn, endpoint=manifest.endpoint)
        if not manifest.member_sign_in:
            return self._harness_runners(target, None)
        if token is None:
            raise UserToolsNeedMemberError()
        return self._harness_runners(target, token())

    async def _prepare(
        self,
        tenant_id: str,
        principal: str,
        agent_id: str,
        spec: AgentSpec,
        revision: int,
        kind: RunKind,
        runner: Runner,
        *,
        deployment_id: str | None = None,
        version: int | None = None,
        knowledge_tools: frozenset[str] = frozenset(),
        conversation_id: str | None = None,
        extra_micro_usd: int = 0,
        cap_seconds: int | None = None,
    ) -> PreparedRun:
        """Reserve budget and record the run before streaming starts, so a missing agent
        or an exceeded budget is a normal error response rather than an error inside an
        open stream. `principal` is a Cognito sub or an API key (`apikey:<id>`)."""
        model = find_capability(spec.model.provider, spec.model.model_id)
        if model is None:
            # AgentSpec validation admits only registry models, so this is a bug.
            raise LookupError(f"no capability entry for {spec.model.model_id}")
        spec = _within(spec, cap_seconds or self._run_cap)
        history: tuple[Exchange, ...] = ()
        if conversation_id is not None:
            cid = conversation_id

            def earlier() -> tuple[Exchange, ...]:
                # Refused unless the caller owns it, before anything is reserved.
                self._chats().get(tenant_id, principal, agent_id, cid)
                return history_window(self._chats().transcript(tenant_id, cid))

            history = await anyio.to_thread.run_sync(earlier)
        # Members only: an API key can stand for many people (ADR-0014).
        memory_actor = (
            actor_id(agent_id, principal)
            if self._memory is not None
            and spec.memory
            and kind is RunKind.INVOKE
            and not principal.startswith("apikey:")
            else None
        )
        started = self._clock()
        run_id = new_run_id()
        reservation = Reservation(
            run_id=run_id,
            month=month_of(started),
            tenant_id=tenant_id,
            user_sub=principal,
            amount_micro_usd=model.worst_case_micro_usd(spec.limits.max_tokens_per_run)
            + (
                worst_case_runtime_micro_usd(spec.limits.timeout_seconds)
                if runner.bills_runtime
                else 0
            )
            + _worst_case_builtins_micro_usd(spec, runner.bills_runtime)
            # One knowledge search per model step is assumed; more are charged too.
            + (
                spec.limits.max_iterations * KNOWLEDGE_SEARCH_MICRO_USD
                if knowledge_tools and runner.bills_runtime
                else 0
            )
            + _input_estimate_micro_usd(model, spec, history, memory_actor is not None)
            + extra_micro_usd,
            expires_at=started + timedelta(seconds=spec.limits.timeout_seconds) + LEASE_GRACE,
        )
        await anyio.to_thread.run_sync(self._usage.acquire, reservation, self._limits, started)
        run = Run(
            id=run_id,
            tenant_id=tenant_id,
            agent_id=agent_id,
            agent_revision=revision,
            kind=kind,
            runner=runner.name,
            status=RunStatus.RUNNING,
            started_at=started,
            started_by=principal,
            deployment_id=deployment_id,
            version=version,
        )
        try:
            if conversation_id is not None:
                await anyio.to_thread.run_sync(
                    self._chats().lock,
                    tenant_id,
                    principal,
                    conversation_id,
                    run_id,
                    reservation.expires_at,
                )
            await anyio.to_thread.run_sync(self._runs.create, run)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self._release(reservation)
            raise
        return PreparedRun(
            spec=spec,
            run=run,
            reservation=reservation,
            model=model,
            runner=runner,
            knowledge_tools=knowledge_tools,
            conversation_id=conversation_id,
            history=history,
            memory_actor=memory_actor,
            extra_micro_usd=extra_micro_usd,
        )

    async def stream(self, prepared: PreparedRun, message: str) -> AsyncGenerator[RunEvent, None]:
        run = prepared.run
        meter = UsageMeter()
        reported: Usage | None = None
        status = RunStatus.CANCELLED
        stop_reason: str | None = None
        error_code: str | None = None
        terminal_seen = False
        code_interpreter_calls = 0  # each is charged an estimate (Task 11)
        knowledge_searches = 0  # each is charged its price (Task 12)
        said: list[str] = []  # the agent's answer, kept for the conversation
        memory_micro_usd = 0
        collector = (
            RunTextCollector() if prepared.spec.record_runs and self._texts is not None else None
        )
        try:
            yield RunStarted(
                run_id=run.id,
                agent_id=run.agent_id,
                agent_revision=run.agent_revision,
                version=run.version,
            )
            # aclosing: if the client disconnects, the runner (and its model call) is
            # closed right away, not whenever the garbage collector gets to it.
            sent = message
            if prepared.memory_actor is not None and self._memory is not None:
                memory_micro_usd += MEMORY_LOOKUP_MICRO_USD
                facts = await anyio.to_thread.run_sync(
                    self._memory.recall, prepared.memory_actor, message
                )
                sent = with_facts(message, facts)
            runner_events = prepared.runner.run(prepared.spec, sent, meter, prepared.history)
            async with aclosing(runner_events) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        said.append(event.text)
                    if collector is not None:
                        collector.see(event)
                    if isinstance(event, ToolCall) and event.name == CODE_INTERPRETER_TOOL_NAME:
                        code_interpreter_calls += 1
                    if isinstance(event, ToolCall) and event.name in prepared.knowledge_tools:
                        knowledge_searches += 1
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
            # Runtime is an estimate from session time in every case (domain/runtime.py).
            bills = prepared.runner.bills_runtime
            runtime = runtime_cost_micro_usd(meter.runtime_seconds) if bills else 0
            runtime += code_interpreter_cost_micro_usd(code_interpreter_calls) if bills else 0
            runtime += knowledge_searches * KNOWLEDGE_SEARCH_MICRO_USD if bills else 0
            answer = "".join(said)
            keep = status is RunStatus.SUCCEEDED and bool(answer.strip())
            if keep and prepared.memory_actor is not None:
                memory_micro_usd += MEMORY_SAVE_MICRO_USD
            runtime += memory_micro_usd  # billed whichever runner answered
            runtime += prepared.extra_micro_usd
            if terminal_seen and reported is not None:
                tokens, estimated = (reported.input_tokens, reported.output_tokens), False
                cost = prepared.model.cost_micro_usd(*tokens) + runtime
            else:
                tokens, estimated = (meter.input_tokens, meter.output_tokens), True
                cost = max(
                    prepared.model.cost_micro_usd(*tokens) + runtime,
                    prepared.reservation_micro_usd,
                )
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
                await self._remember(prepared, message, answer if keep else None)
                await self._finish(prepared, outcome)
                # Last: history must never stand in the way of settling the run.
                if collector is not None:
                    await self._keep_text(prepared, collector, message, answer)

    async def _remember(self, prepared: PreparedRun, message: str, answer: str | None) -> None:
        """Keep a finished exchange in its conversation and in long-term memory; a run
        without an answer only releases the conversation. Failures are logged."""
        run = prepared.run
        principal = run.started_by or ""
        cid = prepared.conversation_id

        def keep() -> None:
            at = self._clock()
            if cid is not None:
                if answer is None:
                    self._chats().unlock(run.tenant_id, principal, cid, run.id)
                elif not self._chats().append(
                    run.tenant_id, principal, cid, run.id, Exchange(message, answer, at)
                ):
                    logger.warning("conversation changed during a run", extra={"run_id": run.id})
            if answer is not None and prepared.memory_actor and self._memory is not None:
                self._memory.save(prepared.memory_actor, cid or run.id, message, answer, at)

        try:
            await anyio.to_thread.run_sync(keep)
        except Exception:
            logger.exception("failed to keep the exchange", extra={"run_id": run.id})

    async def _keep_text(
        self, prepared: PreparedRun, collector: RunTextCollector, message: str, answer: str
    ) -> None:
        """Failed and cancelled runs are kept too: they are the ones worth reading. A
        conversation deleted meanwhile takes this run's text with it."""
        run = prepared.run

        def keep() -> None:
            if self._texts is None:
                return
            if prepared.conversation_id is not None:
                try:
                    self._chats().get(
                        run.tenant_id,
                        run.started_by or "",
                        run.agent_id,
                        prepared.conversation_id,
                    )
                except ConversationNotFoundError:
                    return
            text = collector.text(message, answer, prepared.conversation_id)
            self._texts.put(run.tenant_id, run.agent_id, run.id, text, started=run.started_at)

        try:
            await anyio.to_thread.run_sync(keep)
        except Exception:
            logger.exception("failed to keep the run's text", extra={"run_id": run.id})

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
        def count() -> None:
            if run.kind is RunKind.INVOKE and run.deployment_id is not None:
                self._lifecycle.count_run(
                    run.tenant_id,
                    run.agent_id,
                    run.deployment_id,
                    failed=outcome.status is RunStatus.FAILED,
                    cost=outcome.cost_micro_usd,
                )

        try:
            await anyio.to_thread.run_sync(settle)
        except Exception:
            logger.exception("failed to settle run usage", extra={"run_id": run.id})
        try:
            await anyio.to_thread.run_sync(record)
        except Exception:
            logger.exception("failed to record run outcome", extra={"run_id": run.id})
        try:
            await anyio.to_thread.run_sync(count)
        except Exception:
            logger.exception("failed to count the run", extra={"run_id": run.id})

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
