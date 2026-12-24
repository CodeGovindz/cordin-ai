"""The asynchronous publish flow (Task 9, ADR-0009): endpoint slots, promotion,
failures, the background worker's resume and leases, and cleanup of deleted agents."""

import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cordin.domain.builtins import BuiltinTool
from cordin.domain.drift import DriftFinding
from cordin.domain.lifecycle import (
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    JobKind,
    Manifest,
)
from cordin.domain.workspaces import Role
from cordin.repositories.agents import AgentRepository
from cordin.repositories.lifecycle import LifecycleRepository, NoPreviousDeploymentError
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.services.publishing import (
    BackgroundJobRunner,
    DeployedVersion,
    Heartbeat,
    PublishingService,
    base_manifest,
)
from tests.support.agents import make_spec
from tests.support.dynamodb import TABLE, LocalDynamo


class FakeBuilder:
    """Records what it was asked to do; can fail or block on request."""

    name = "agentcore_harness"

    def __init__(self) -> None:
        self.builds: list[int] = []
        self.promotions: list[tuple[int, str | None]] = []
        self.cleanups: list[str] = []
        self.releases: list[frozenset[int]] = []
        self.retained_user_tools: list[bool] = []
        self.retained_builtins: list[frozenset[BuiltinTool]] = []
        self.findings: list[DriftFinding] = []
        self.fail_promotion = False
        self.hold_promotion: threading.Event | None = None
        self.promoting = threading.Event()

    def build(
        self,
        deployment: Deployment,
        version: AgentVersion,
        harness: HarnessRecord | None,
        retained_models: frozenset[str],
        heartbeat: Heartbeat,
        *,
        retained_user_tools: bool = False,
        retained_builtins: frozenset[BuiltinTool] = frozenset(),
    ) -> tuple[Manifest, HarnessRecord | None]:
        self.builds.append(version.number)
        self.retained_user_tools.append(retained_user_tools)
        self.retained_builtins.append(retained_builtins)
        record = harness or HarnessRecord(
            harness_name="cordin_dev_x",
            harness_id="cordin_dev_x-AbCdE12345",
            harness_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/x",
            role_name="r",
            role_arn="arn:aws:iam::000000000000:role/r",
        )
        manifest = base_manifest(self.name, version).model_copy(
            update={
                "harness_id": record.harness_id,
                "harness_arn": record.harness_arn,
                "harness_version": str(version.number),
            }
        )
        return manifest, record

    def promote(
        self, deployment: Deployment, harness: HarnessRecord | None, heartbeat: Heartbeat
    ) -> Manifest:
        self.promotions.append((deployment.version, deployment.endpoint))
        self.promoting.set()
        if self.hold_promotion is not None:
            self.hold_promotion.wait(10)
        if self.fail_promotion:
            raise RuntimeError("endpoint build failed")
        assert deployment.manifest is not None
        return deployment.manifest.model_copy(update={"endpoint": deployment.endpoint})

    def cleanup(self, harness: HarnessRecord, heartbeat: Heartbeat) -> None:
        self.cleanups.append(harness.harness_id)

    def release(
        self, harness: HarnessRecord | None, keep: frozenset[int], heartbeat: Heartbeat
    ) -> None:
        self.releases.append(keep)

    def drift(
        self, harness: HarnessRecord | None, deployed: Sequence[DeployedVersion]
    ) -> list[DriftFinding]:
        return list(self.findings)


class Parked:
    """A runner that keeps jobs instead of running them, like a backend that stopped."""

    def __init__(self) -> None:
        self.jobs: list[Any] = []

    def submit(self, job: Any) -> None:
        self.jobs.append(job)


def clock() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
def owner() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def setup(
    dynamodb_local: LocalDynamo, owner: str
) -> tuple[PublishingService, LifecycleRepository, FakeBuilder, str, str]:
    agents = AgentRepository(dynamodb_local.client, TABLE)
    life = LifecycleRepository(
        dynamodb_local.client, TABLE, clock=clock, jobs_partition=f"JOBS-{uuid.uuid4().hex}"
    )
    workspaces = WorkspaceRepository(dynamodb_local.client, TABLE)
    ws = workspaces.create(owner, None, "Acme").id
    agent = agents.create(ws, make_spec())
    builder = FakeBuilder()
    service = PublishingService(agents, life, workspaces, builder)
    for _ in range(4):
        life.create_version(agent, expected_revision=1, actor=owner)
    return service, life, builder, ws, agent.id


Setup = tuple[PublishingService, LifecycleRepository, FakeBuilder, str, str]


def test_slots_alternate_and_previous_stays_for_rollback(setup: Setup, owner: str) -> None:
    service, life, builder, ws, agent = setup

    deployments = [service.publish(ws, agent, n, actor=owner) for n in (1, 2, 3)]

    assert [d.state for d in deployments] == [DeploymentState.LIVE] * 3
    assert builder.promotions == [(1, "slot_a"), (2, "slot_b"), (3, "slot_a")]
    pointer = life.pointer(ws, agent)
    assert (pointer.live, pointer.previous) == (deployments[2].id, deployments[1].id)
    live = life.deployment(ws, agent, deployments[2].id)
    assert live.manifest is not None
    assert live.manifest.endpoint == "slot_a"
    service.rollback(ws, agent, actor=owner)
    assert life.pointer(ws, agent).live == deployments[1].id  # on slot_b, untouched
    assert life.pending_jobs() == []


def test_promotion_releases_previous_and_blocks_rollback_until_done(
    setup: Setup, owner: str
) -> None:
    service, life, builder, ws, agent = setup
    first = service.publish(ws, agent, 1, actor=owner)
    second = service.publish(ws, agent, 2, actor=owner)
    builder.hold_promotion = threading.Event()
    builder.promoting.clear()  # set by the two publishes above
    publisher = threading.Thread(
        target=service.publish, args=(ws, agent, 3), kwargs={"actor": owner}
    )
    publisher.start()
    try:
        assert builder.promoting.wait(10)
        pointer = life.pointer(ws, agent)
        assert (pointer.live, pointer.previous) == (second.id, None)
        assert life.deployment(ws, agent, first.id).state is DeploymentState.RETIRED
        with pytest.raises(NoPreviousDeploymentError):
            service.rollback(ws, agent, actor=owner)
    finally:
        builder.hold_promotion.set()
        publisher.join(10)

    assert life.pointer(ws, agent).previous == second.id


def test_failed_promotion_keeps_live_serving(setup: Setup, owner: str) -> None:
    service, life, builder, ws, agent = setup
    live = service.publish(ws, agent, 1, actor=owner)
    builder.fail_promotion = True

    failed = service.publish(ws, agent, 2, actor=owner)

    assert failed.state is DeploymentState.BUILD_FAILED
    pointer = life.pointer(ws, agent)
    assert (pointer.live, pointer.candidate) == (live.id, None)
    assert life.deployment(ws, agent, live.id).state is DeploymentState.LIVE
    assert life.pending_jobs() == []


def test_background_worker_resumes_parked_jobs(setup: Setup, owner: str) -> None:
    """A backend that stopped mid-publish: the next start finishes the work."""
    service, life, builder, ws, agent = setup
    service.runner = Parked()
    building = service.publish(ws, agent, 1, actor=owner)
    assert building.state is DeploymentState.BUILDING
    assert [j.kind for j in life.pending_jobs()] == [JobKind.BUILD]

    worker = BackgroundJobRunner(service, life, clock=clock)
    service.runner = worker
    worker.start()
    try:
        assert wait_for(
            lambda: life.deployment(ws, agent, building.id).state is DeploymentState.LIVE
        )
    finally:
        worker.stop()
    assert builder.builds == [1]
    assert life.pending_jobs() == []


def test_a_leased_job_is_left_to_its_worker(setup: Setup, owner: str) -> None:
    service, life, builder, ws, agent = setup
    service.runner = Parked()
    building = service.publish(ws, agent, 1, actor=owner)
    [job] = life.pending_jobs()
    assert life.claim_job(job.id, owner="other-process", until=clock() + timedelta(minutes=2))

    worker = BackgroundJobRunner(service, life, clock=clock)
    worker.start()
    time.sleep(1)
    worker.stop()

    assert builder.builds == []
    assert life.deployment(ws, agent, building.id).state is DeploymentState.BUILDING
    # An expired lease can be taken over.
    assert life.claim_job(job.id, owner="x", until=clock() + timedelta(minutes=2)) is False
    assert life.claim_job(job.id, owner="other-process", until=clock() - timedelta(seconds=1))
    assert life.claim_job(job.id, owner="x", until=clock() + timedelta(minutes=2))


def test_deleting_a_published_agent_cleans_up_its_harness(setup: Setup, owner: str) -> None:
    service, life, builder, ws, agent = setup
    service.publish(ws, agent, 1, actor=owner)
    harness = life.harness(ws, agent)
    assert harness is not None

    service.delete_agent(ws, agent, actor=owner, role=Role.OWNER)

    assert builder.cleanups == [harness.harness_id]
    assert life.harness(ws, agent) is None
    assert life.pending_jobs() == []


def test_with_approval_the_version_waits_built_then_promotes(
    setup: Setup, owner: str, dynamodb_local: LocalDynamo
) -> None:
    service, _life, builder, ws, agent = setup
    workspaces = WorkspaceRepository(dynamodb_local.client, TABLE)
    other = str(uuid.uuid4())
    invite = workspaces.create_invite(ws, "o@example.com", Role.OWNER, owner)
    workspaces.accept_invite(ws, invite.id, other, "o@example.com")
    workspaces.set_require_approval(ws, True, actor=owner)

    waiting = service.publish(ws, agent, 1, actor=owner)
    assert waiting.state is DeploymentState.AWAITING_APPROVAL
    assert (builder.builds, builder.promotions) == ([1], [])

    approved = service.approve(ws, agent, waiting.id, actor=other)
    assert approved.state is DeploymentState.LIVE
    assert builder.promotions == [(1, "slot_a")]


def wait_for(done: Any, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(autouse=True)
def _no_leftover_threads() -> Iterator[None]:
    before = {t.name for t in threading.enumerate()}
    yield
    assert not [
        t
        for t in threading.enumerate()
        if t.name == "publish-worker" and t.name not in before and t.is_alive()
    ]
