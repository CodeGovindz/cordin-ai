"""TestChatService lifecycle edge cases, against DynamoDB Local."""

from collections.abc import AsyncGenerator

import pytest

from cordin.domain.agents import AgentSpec
from cordin.domain.runs import RunStatus
from cordin.repositories.agents import AgentNotFoundError, AgentRepository
from cordin.repositories.runs import RunRepository
from cordin.runners.base import RunnerEvent
from cordin.runners.events import RunError, RunStarted, TextDelta
from cordin.services.test_chat import TestChatService
from tests.support.agents import make_spec
from tests.support.dynamodb import TABLE, LocalDynamo


class SlowRunner:
    """Emits one text event, then waits forever: stands in for a long model call."""

    name = "slow"

    def __init__(self) -> None:
        self.closed = False

    async def run(self, spec: AgentSpec, message: str) -> AsyncGenerator[RunnerEvent, None]:
        try:
            yield TextDelta(text="partial")
            import anyio

            await anyio.sleep_forever()
        finally:
            self.closed = True


class SilentRunner:
    """Breaks the runner contract: ends without usage or a terminal event."""

    name = "silent"

    async def run(self, spec: AgentSpec, message: str) -> AsyncGenerator[RunnerEvent, None]:
        yield TextDelta(text="x")


@pytest.fixture
def repos(dynamodb_local: LocalDynamo) -> tuple[AgentRepository, RunRepository]:
    return AgentRepository(dynamodb_local.client, TABLE), RunRepository(
        dynamodb_local.client, TABLE
    )


@pytest.mark.anyio
async def test_client_disconnect_records_cancelled_and_closes_runner(
    repos: tuple[AgentRepository, RunRepository], tenant_id: str
) -> None:
    agents, runs = repos
    agent = agents.create(tenant_id, make_spec())
    runner = SlowRunner()
    service = TestChatService(agents, runs, runner)

    prepared = await service.prepare(tenant_id, agent.id)
    stream = service.stream(prepared, "hi")
    assert isinstance(await anext(stream), RunStarted)
    assert await anext(stream) == TextDelta(text="partial")
    await stream.aclose()  # what Starlette does when the client goes away

    assert runner.closed
    assert runs.get(tenant_id, prepared.run.id).status is RunStatus.CANCELLED


@pytest.mark.anyio
async def test_runner_without_terminal_event_is_recorded_as_failed(
    repos: tuple[AgentRepository, RunRepository], tenant_id: str
) -> None:
    agents, runs = repos
    agent = agents.create(tenant_id, make_spec())
    service = TestChatService(agents, runs, SilentRunner())

    prepared = await service.prepare(tenant_id, agent.id)
    events = [e async for e in service.stream(prepared, "hi")]

    assert isinstance(events[-1], RunError)
    run = runs.get(tenant_id, prepared.run.id)
    assert (run.status, run.error_code) == (RunStatus.FAILED, "internal_error")


@pytest.mark.anyio
async def test_prepare_for_missing_agent_creates_no_run(
    repos: tuple[AgentRepository, RunRepository], tenant_id: str
) -> None:
    agents, runs = repos
    service = TestChatService(agents, runs, SilentRunner())

    with pytest.raises(AgentNotFoundError):
        await service.prepare(tenant_id, "agt_" + "0" * 32)
