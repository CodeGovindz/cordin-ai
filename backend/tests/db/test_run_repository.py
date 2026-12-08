from datetime import UTC, datetime

import pytest

from cordin.domain.runs import Run, RunKind, RunStatus, new_run_id
from cordin.repositories.runs import RunAlreadyFinishedError, RunNotFoundError, RunRepository
from tests.support.dynamodb import TABLE, LocalDynamo


@pytest.fixture
def runs(dynamodb_local: LocalDynamo) -> RunRepository:
    return RunRepository(dynamodb_local.client, TABLE)


def new_run(tenant_id: str) -> Run:
    return Run(
        id=new_run_id(),
        tenant_id=tenant_id,
        agent_id="agt_" + "a" * 32,
        agent_revision=3,
        kind=RunKind.TEST_CHAT,
        runner="local_strands",
        status=RunStatus.RUNNING,
        started_at=datetime.now(UTC),
    )


def test_finish_records_outcome_once(runs: RunRepository, tenant_id: str) -> None:
    run = new_run(tenant_id)
    runs.create(run)

    runs.finish(
        tenant_id,
        run.id,
        status=RunStatus.SUCCEEDED,
        ended_at=datetime.now(UTC),
        input_tokens=10,
        output_tokens=2,
        stop_reason="end_turn",
    )
    with pytest.raises(RunAlreadyFinishedError):
        runs.finish(
            tenant_id,
            run.id,
            status=RunStatus.FAILED,
            ended_at=datetime.now(UTC),
            input_tokens=0,
            output_tokens=0,
            error_code="internal_error",
        )

    stored = runs.get(tenant_id, run.id)
    assert (stored.status, stored.stop_reason, stored.error_code) == (
        RunStatus.SUCCEEDED,
        "end_turn",
        None,
    )
    assert (stored.input_tokens, stored.output_tokens, stored.agent_revision) == (10, 2, 3)


def test_finish_unknown_run(runs: RunRepository, tenant_id: str) -> None:
    with pytest.raises(RunNotFoundError):
        runs.finish(
            tenant_id,
            new_run_id(),
            status=RunStatus.FAILED,
            ended_at=datetime.now(UTC),
            input_tokens=0,
            output_tokens=0,
        )


def test_runs_are_invisible_to_other_tenants(runs: RunRepository, tenant_id: str) -> None:
    run = new_run(tenant_id)
    runs.create(run)

    with pytest.raises(RunNotFoundError):
        runs.get("t-someone-else", run.id)
