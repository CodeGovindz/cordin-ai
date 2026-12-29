"""Hosted publish jobs (Task 15b, ADR-0017): leases and retries, the queue and its worker,
and the daily check."""

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cordin.domain.drift import DriftClass, DriftFinding
from cordin.domain.evaluation import CaseResult, EvalCase
from cordin.domain.lifecycle import AgentVersion, Deployment, DeploymentState, Job, JobKind
from cordin.integrations.job_queue import SqsJobRunner
from cordin.repositories.agents import AgentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.services.daily_check import DailyCheck
from cordin.services.publishing import MAX_ATTEMPTS, Heartbeat, PublishingService, run_claimed
from cordin.worker import run_records, sweep
from tests.db.test_publish_worker import FakeBuilder, Parked
from tests.support.agents import make_spec
from tests.support.dynamodb import TABLE, LocalDynamo


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


class FakeQueue:
    """Stands in for SQS: what was sent, as the worker receives it."""

    def __init__(self, *, fail: bool = False) -> None:
        self.records: list[dict[str, Any]] = []
        self.fail = fail

    def send_message(self, *, QueueUrl: str, MessageBody: str) -> None:  # noqa: N803
        if self.fail:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, "SendMessage")
        self.records.append({"body": MessageBody})

    def take(self) -> list[dict[str, Any]]:
        taken, self.records = self.records, []
        return taken


class NeverRun:
    def run(
        self, deployment: Deployment, version: AgentVersion, heartbeat: Heartbeat
    ) -> list[CaseResult]:
        raise AssertionError("an interrupted evaluation must not run its cases again")


class Setup:
    def __init__(self, dynamodb: LocalDynamo, *, cases: Sequence[EvalCase] = ()) -> None:
        self.clock = Clock()
        self.owner = str(uuid.uuid4())
        agents = AgentRepository(dynamodb.client, TABLE)
        self.life = LifecycleRepository(
            dynamodb.client, TABLE, clock=self.clock, jobs_partition=f"JOBS-{uuid.uuid4().hex}"
        )
        workspaces = WorkspaceRepository(dynamodb.client, TABLE)
        self.ws = workspaces.create(self.owner, None, "Acme").id
        agent = agents.create(self.ws, make_spec())
        self.agent = agent.id
        self.builder = FakeBuilder()
        self.service = PublishingService(agents, self.life, workspaces, self.builder)
        self.life.create_version(agent, expected_revision=1, actor=self.owner, cases=list(cases))

    def parked_publish(self) -> Job:
        self.service.runner = Parked()
        self.service.evaluator = self.service.evaluator or NeverRun()
        self.service.publish(self.ws, self.agent, 1, actor=self.owner)
        [job] = self.life.pending_jobs()
        return job

    def state(self) -> DeploymentState:
        [deployment] = self.life.deployments(self.ws, self.agent)
        return deployment.state

    def cut_off(self, job_id: str, times: int) -> None:
        """A worker that starts the job and dies, `times` times over."""
        for _ in range(times):
            assert self.life.claim_job(job_id, owner="dead", until=self.clock(), start=True)
            self.clock.now += timedelta(days=2)

    def run(self, job_id: str) -> list[Job]:
        return run_claimed(
            self.service, self.life, job_id, owner=str(uuid.uuid4()), clock=self.clock
        )


@pytest.fixture
def setup(dynamodb_local: LocalDynamo) -> Setup:
    return Setup(dynamodb_local)


# ------------------------------------------------------------------ leases and retries


def test_each_start_is_counted_and_a_renewal_is_not(setup: Setup) -> None:
    job = setup.parked_publish()
    until = setup.clock() + timedelta(minutes=2)

    assert setup.life.claim_job(job.id, owner="a", until=until, start=True)
    assert setup.life.claim_job(job.id, owner="a", until=until)
    assert not setup.life.claim_job(job.id, owner="b", until=until, start=True)

    found = setup.life.job(job.id)
    assert found is not None
    assert found.attempts == 1


def test_a_job_comes_due_again_after_a_growing_wait(setup: Setup) -> None:
    job = setup.parked_publish()
    assert [j.id for j in setup.life.overdue_jobs()] == [job.id]  # never started

    waits = []
    for _ in range(3):
        assert setup.life.claim_job(job.id, owner="w", until=setup.clock(), start=True)
        waited = 0
        while not setup.life.overdue_jobs():
            setup.clock.now += timedelta(minutes=1)
            waited += 1
        waits.append(waited)

    assert waits == [2, 4, 8]


def test_a_leased_job_is_not_due(setup: Setup) -> None:
    job = setup.parked_publish()
    until = setup.clock() + timedelta(minutes=2)
    assert setup.life.claim_job(job.id, owner="w", until=until, start=True)

    assert setup.life.overdue_jobs() == []


@pytest.mark.parametrize("starts", [MAX_ATTEMPTS - 1, MAX_ATTEMPTS])
def test_a_build_that_keeps_being_cut_off_is_given_up(setup: Setup, starts: int) -> None:
    job = setup.parked_publish()
    setup.cut_off(job.id, starts)

    follow_ups = setup.run(job.id)

    if starts < MAX_ATTEMPTS:
        assert setup.builder.builds == [1]
        assert [j.kind for j in follow_ups] == [JobKind.PROMOTE]
    else:
        assert setup.builder.builds == []
        assert setup.state() is DeploymentState.BUILD_FAILED
        assert setup.life.pending_jobs() == []


def test_interrupted_test_cases_are_never_run_again(dynamodb_local: LocalDynamo) -> None:
    """A case may call a tool that writes."""
    case = EvalCase(name="files a ticket", message="file it", contains=["filed"])
    setup = Setup(dynamodb_local, cases=[case])
    build = setup.parked_publish()
    [evaluate] = setup.run(build.id)
    assert evaluate.kind is JobKind.EVALUATE
    setup.cut_off(evaluate.id, 1)

    setup.run(evaluate.id)

    assert setup.state() is DeploymentState.EVALUATION_FAILED
    [deployment] = setup.life.deployments(setup.ws, setup.agent)
    evaluation = setup.life.evaluation(setup.ws, setup.agent, deployment.id)
    assert evaluation is not None
    assert evaluation.cases[0].failures == ["the test run was interrupted; publish again"]


def test_a_finished_job_is_ignored(setup: Setup) -> None:
    job = setup.parked_publish()
    setup.life.finish_job(job.id)

    assert setup.run(job.id) == []
    assert setup.builder.builds == []


# ------------------------------------------------------------------ queue and worker


def test_the_worker_takes_a_publish_to_live_through_the_queue(setup: Setup) -> None:
    queue = FakeQueue()
    setup.service.runner = SqsJobRunner(queue, "https://sqs.example/q")
    setup.service.publish(setup.ws, setup.agent, 1, actor=setup.owner)
    assert setup.state() is DeploymentState.BUILDING

    for _ in range(3):
        run_records(
            queue.take(), setup.service, setup.life, owner=str(uuid.uuid4()), clock=setup.clock
        )

    assert setup.state() is DeploymentState.LIVE
    assert setup.life.pending_jobs() == []


def test_a_message_that_cannot_be_sent_is_sent_by_the_sweep(setup: Setup) -> None:
    setup.service.runner = SqsJobRunner(FakeQueue(fail=True), "https://sqs.example/q")
    setup.service.publish(setup.ws, setup.agent, 1, actor=setup.owner)  # does not fail
    queue = FakeQueue()
    setup.service.runner = SqsJobRunner(queue, "https://sqs.example/q")

    assert sweep(setup.service, setup.life) == 1

    [record] = queue.records
    assert json.loads(record["body"]) == {"job_id": setup.life.pending_jobs()[0].id}


def test_a_failing_job_does_not_fail_the_message(setup: Setup) -> None:
    """The message is done with; the sweep decides when to try again."""
    setup.parked_publish()

    run_records(
        [{"body": "not json"}, {"body": '{"job_id": "no-such-job"}'}],
        setup.service,
        setup.life,
        owner="w",
        clock=setup.clock,
    )

    assert len(setup.life.pending_jobs()) == 1


# ------------------------------------------------------------------ daily check


def test_the_daily_check_reports_drift_and_retiring_models(setup: Setup) -> None:
    deployment = setup.service.publish(setup.ws, setup.agent, 1, actor=setup.owner)
    setup.builder.findings = [
        DriftFinding(
            drift_class=DriftClass.OUT_OF_BAND,
            deployment_id=deployment.id,
            resource="harness",
            expected="present",
            actual="missing",
        )
    ]
    sent: list[tuple[str, str]] = []
    check = DailyCheck(
        setup.service,
        setup.life,
        models=["old-model", "good-model", "unknown-model"],
        model_status={"old-model": "LEGACY", "good-model": "ACTIVE"}.get,
        notify=lambda subject, body: sent.append((subject, body)),
    )

    lines = check.run()

    mine = [line for line in lines if setup.agent in line]
    assert mine == [
        f"workspace {setup.ws}, agent {setup.agent}: harness: expected present, found missing"
    ]
    assert "model old-model: AWS lists it as LEGACY" in lines
    assert not [line for line in lines if "good-model" in line or "unknown-model" in line]
    [(subject, body)] = sent
    assert subject == f"Cordin daily check: {len(lines)} to look at"
    assert body == "\n".join(lines)


def test_the_daily_check_sends_nothing_when_all_is_well(setup: Setup) -> None:
    setup.service.publish(setup.ws, setup.agent, 1, actor=setup.owner)
    sent: list[str] = []

    lines = DailyCheck(
        setup.service,
        setup.life,
        models=["good-model"],
        model_status=lambda _: "ACTIVE",
        notify=lambda subject, _: sent.append(subject),
    ).run()

    assert lines == []
    assert sent == []
