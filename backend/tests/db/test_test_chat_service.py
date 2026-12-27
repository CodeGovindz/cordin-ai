"""RunService lifecycle edge cases, against DynamoDB Local."""

import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from datetime import UTC, datetime

import anyio
import pytest

from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.runs import RunStatus
from cordin.domain.usage import Scope, UsageLimits, month_of
from cordin.repositories.agents import AgentNotFoundError, AgentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.usage import UsageRepository
from cordin.runners.base import Runner, RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, RunStarted, StopReason, TextDelta, Usage
from cordin.services.runs import RunService
from tests.support.agents import make_spec
from tests.support.dynamodb import TABLE, LocalDynamo
from tests.support.usage import LIMITS


@pytest.fixture
def user() -> str:
    return str(uuid.uuid4())  # the shared database needs a fresh user meter per test


class SlowRunner:
    """Reports some usage, emits one text event, then waits forever: a long model call."""

    name = "slow"
    bills_runtime = False

    def __init__(self) -> None:
        self.closed = False

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        try:
            meter.record(100, 10)  # an earlier model call that finished
            yield TextDelta(text="partial")
            await anyio.sleep_forever()
        finally:
            self.closed = True


class SilentRunner:
    """Breaks the runner contract: ends without usage or a terminal event."""

    name = "silent"
    bills_runtime = False

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        yield TextDelta(text="x")


class ReportingRunner:
    name = "reporting"
    bills_runtime = False

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        meter.record(1_000, 100)
        yield Usage(input_tokens=1_000, output_tokens=100)
        yield Done(stop_reason=StopReason.END_TURN)


class RuntimeBillingRunner(ReportingRunner):
    """Like a harness run: 1,000/100 tokens and 10 s of runtime session time."""

    name = "billing"
    bills_runtime = True

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        try:
            async for event in super().run(spec, message, meter):
                yield event
        finally:
            # As HarnessRunner does: in cleanup, which runs when the caller closes it.
            meter.record_runtime(10)


@pytest.fixture
def repos(dynamodb_local: LocalDynamo) -> tuple[AgentRepository, RunRepository, UsageRepository]:
    return (
        AgentRepository(dynamodb_local.client, TABLE),
        RunRepository(dynamodb_local.client, TABLE),
        UsageRepository(dynamodb_local.client, TABLE, platform_id=uuid.uuid4().hex),
    )


Make = Callable[..., RunService]


@pytest.fixture
def make(
    repos: tuple[AgentRepository, RunRepository, UsageRepository], dynamodb_local: LocalDynamo
) -> Make:
    def build(runner: Runner, limits: UsageLimits = LIMITS) -> RunService:
        agents, runs, usage = repos
        lifecycle = LifecycleRepository(
            dynamodb_local.client, TABLE, clock=lambda: datetime.now(UTC)
        )
        return RunService(agents, lifecycle, runs, runner, usage, limits)

    return build


@pytest.mark.anyio
async def test_client_disconnect_records_cancelled_and_closes_runner(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    agents, runs, _ = repos
    agent = agents.create(tenant_id, make_spec())
    runner = SlowRunner()
    service = make(runner)

    prepared = await service.prepare_test_chat(tenant_id, user, agent.id)
    stream = service.stream(prepared, "hi")
    assert isinstance(await anext(stream), RunStarted)
    assert await anext(stream) == TextDelta(text="partial")
    await stream.aclose()  # what Starlette does when the client goes away

    assert runner.closed
    assert runs.get(tenant_id, prepared.run.id).status is RunStatus.CANCELLED


@pytest.mark.anyio
async def test_disconnected_run_is_not_free(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    """Regression: a client that disconnects mid-run was recorded with 0 tokens and no
    cost, so disconnecting early would have bypassed budgets (Task 6). The model call
    in flight is billed by Bedrock but its usage is never reported, so the run is
    charged its full reservation and marked as estimated (ADR-0006)."""
    agents, runs, usage = repos
    agent = agents.create(tenant_id, make_spec())
    service = make(SlowRunner())

    prepared = await service.prepare_test_chat(tenant_id, user, agent.id)
    stream = service.stream(prepared, "hi")
    await anext(stream)
    await anext(stream)
    await stream.aclose()

    run = runs.get(tenant_id, prepared.run.id)
    assert run.cost_micro_usd == prepared.reservation_micro_usd > 0
    assert run.usage_estimated is True
    assert (run.input_tokens, run.output_tokens) == (100, 10)  # what the runner knew
    month = usage.month(tenant_id, user, month_of(run.started_at), LIMITS, run.started_at)
    assert month[Scope.WORKSPACE].spent_micro_usd == prepared.reservation_micro_usd
    assert month[Scope.WORKSPACE].reserved_micro_usd == 0


@pytest.mark.anyio
async def test_reported_usage_is_charged_at_model_prices(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    agents, runs, usage = repos
    agent = agents.create(tenant_id, make_spec())
    service = make(ReportingRunner())

    prepared = await service.prepare_test_chat(tenant_id, user, agent.id)
    _ = [e async for e in service.stream(prepared, "hi")]

    run = runs.get(tenant_id, prepared.run.id)
    # Nova 2 Lite: 1,000 x $0.33/M + 100 x $2.75/M = $0.000605 = 605 micro-USD.
    assert (run.cost_micro_usd, run.usage_estimated) == (605, False)
    assert run.started_by == user
    month = usage.month(tenant_id, user, month_of(run.started_at), LIMITS, run.started_at)
    for scope in (Scope.WORKSPACE, Scope.USER):
        assert (month[scope].spent_micro_usd, month[scope].runs) == (605, 1)
        assert (month[scope].input_tokens, month[scope].output_tokens) == (1_000, 100)
        assert month[scope].active_runs == 0


@pytest.mark.anyio
async def test_runtime_is_reserved_and_charged_for_runners_that_bill_it(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    agents, runs, _ = repos
    agent = agents.create(tenant_id, make_spec())
    service = make(RuntimeBillingRunner())

    prepared = await service.prepare_test_chat(tenant_id, user, agent.id)
    _ = [e async for e in service.stream(prepared, "hi")]

    # Model worst case 55,000 + runtime for 300 s + 30 s overhead (42,185).
    assert prepared.reservation_micro_usd == 55_000 + 42_185
    # Tokens 605 + 10 s of runtime (1,279).
    assert runs.get(tenant_id, prepared.run.id).cost_micro_usd == 605 + 1_279


@pytest.mark.anyio
async def test_runner_without_terminal_event_is_recorded_as_failed(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    agents, runs, _ = repos
    agent = agents.create(tenant_id, make_spec())
    service = make(SilentRunner())

    prepared = await service.prepare_test_chat(tenant_id, user, agent.id)
    events = [e async for e in service.stream(prepared, "hi")]

    assert isinstance(events[-1], RunError)
    run = runs.get(tenant_id, prepared.run.id)
    assert (run.status, run.error_code) == (RunStatus.FAILED, "internal_error")
    assert (run.cost_micro_usd, run.usage_estimated) == (prepared.reservation_micro_usd, True)


@pytest.mark.anyio
async def test_prepare_for_missing_agent_creates_no_run_and_reserves_nothing(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
) -> None:
    _, _, usage = repos
    service = make(SilentRunner())

    with pytest.raises(AgentNotFoundError):
        await service.prepare_test_chat(tenant_id, user, "agt_" + "0" * 32)

    now = datetime.now(UTC)
    month = usage.month(tenant_id, user, month_of(now), LIMITS, now)
    assert month[Scope.WORKSPACE].active_runs == 0


@pytest.mark.anyio
async def test_reservation_is_released_if_the_run_record_cannot_be_written(
    repos: tuple[AgentRepository, RunRepository, UsageRepository],
    make: Make,
    tenant_id: str,
    user: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agents, runs, usage = repos
    agent = agents.create(tenant_id, make_spec())
    service = make(SilentRunner())

    def broken(_: object) -> None:
        raise RuntimeError("storage down")

    monkeypatch.setattr(runs, "create", broken)
    with pytest.raises(RuntimeError):
        await service.prepare_test_chat(tenant_id, user, agent.id)

    now = datetime.now(UTC)
    month = usage.month(tenant_id, user, month_of(now), LIMITS, now)
    assert (month[Scope.WORKSPACE].active_runs, month[Scope.WORKSPACE].runs) == (0, 0)
    assert month[Scope.WORKSPACE].spent_micro_usd == 0
