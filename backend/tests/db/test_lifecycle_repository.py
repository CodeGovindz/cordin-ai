"""LifecycleRepository under concurrency, against DynamoDB Local (ADR-0005)."""

import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from cordin.core.errors import ConflictError
from cordin.domain.agents import Agent
from cordin.domain.lifecycle import DeploymentState, Manifest, Pointer, spec_hash
from cordin.domain.workspaces import Role
from cordin.repositories.agents import AgentRepository
from cordin.repositories.lifecycle import LifecycleChangedError, LifecycleRepository
from cordin.repositories.workspaces import WorkspaceRepository
from tests.support.agents import make_spec
from tests.support.dynamodb import TABLE, LocalDynamo


def clock() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
def repos(
    dynamodb_local: LocalDynamo,
) -> tuple[AgentRepository, LifecycleRepository, WorkspaceRepository]:
    return (
        AgentRepository(dynamodb_local.client, TABLE),
        LifecycleRepository(dynamodb_local.client, TABLE, clock=clock),
        WorkspaceRepository(dynamodb_local.client, TABLE),
    )


@pytest.fixture
def owner() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def workspace(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository], owner: str
) -> str:
    return repos[2].create(owner, None, "Acme").id


@pytest.fixture
def agent(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository], workspace: str
) -> Agent:
    return repos[0].create(workspace, make_spec())


def manifest() -> Manifest:
    return Manifest(
        builder="test",
        version=1,
        draft_revision=1,
        spec_hash="x",
        model_provider="bedrock",
        model_id="m",
        model_price_checked_on="2026-12-15",
    )


def race(fn: Callable[[int], object], n: int) -> list[str]:
    def attempt(i: int) -> str:
        try:
            fn(i)
        except ConflictError:
            return "refused"
        return "ok"

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(attempt, range(n)))


def test_spec_hash_is_canonical() -> None:
    a = make_spec(instructions="x", description="y")
    b = make_spec(description="y", instructions="x")
    assert spec_hash(a) == spec_hash(b)
    assert spec_hash(a) != spec_hash(make_spec(instructions="z", description="y"))


def test_concurrent_versions_never_share_a_number(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository],
    agent: Agent,
    owner: str,
) -> None:
    _, life, _ = repos

    outcomes = race(lambda _: life.create_version(agent, expected_revision=1, actor=owner), 6)

    created = life.versions(agent.tenant_id, agent.id, limit=100)
    assert len(created) == outcomes.count("ok") >= 1
    assert sorted(v.number for v in created) == list(range(1, len(created) + 1))


def test_concurrent_publishes_start_one_deployment(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository],
    agent: Agent,
    owner: str,
) -> None:
    _, life, _ = repos
    life.create_version(agent, expected_revision=1, actor=owner)

    outcomes = race(lambda _: life.start_deployment(agent.tenant_id, agent.id, 1, actor=owner), 5)

    assert outcomes.count("ok") == 1
    assert len(life.deployments(agent.tenant_id, agent.id)) == 1


def test_approve_and_rollback_cannot_interleave(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository],
    agent: Agent,
    owner: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, life, _ = repos
    t, a = agent.tenant_id, agent.id
    for _ in range(3):
        life.create_version(agent, expected_revision=1, actor=owner)
    for number in (1, 2):
        d = life.start_deployment(t, a, number, actor=owner)
        life.mark_built(t, a, d.id, manifest())
        life.approve(t, a, d.id, approver=owner)
        life.finish_promotion(t, a, d.id, manifest())
    waiting = life.start_deployment(t, a, 3, actor=owner)
    life.mark_built(t, a, waiting.id, manifest())

    # Both read the same pointer before either writes. Without this the threads may run
    # one after the other, and then both succeeding is correct (CI run 36): only the
    # overlap tests the pointer's conditional write.
    both_read = threading.Barrier(2, timeout=10)
    real_pointer = life.pointer
    before = life.pointer(t, a)
    first_read: set[int] = set()

    def pointer_then_wait(tenant_id: str, agent_id: str) -> Pointer:
        found = real_pointer(tenant_id, agent_id)
        if threading.get_ident() not in first_read:
            first_read.add(threading.get_ident())
            both_read.wait()
        return found

    monkeypatch.setattr(life, "pointer", pointer_then_wait)

    def act(i: int) -> object:
        if i % 2:
            return life.rollback(t, a, actor=owner)
        return life.approve(t, a, waiting.id, approver=owner)

    outcomes = race(act, 2)
    monkeypatch.undo()

    assert outcomes.count("ok") == 1, outcomes
    pointer = life.pointer(t, a)
    live = [d for d in life.deployments(t, a) if d.state is DeploymentState.LIVE]
    previous = [d for d in life.deployments(t, a) if d.state is DeploymentState.PREVIOUS]
    assert [d.id for d in live] == [pointer.live]
    assert [d.id for d in previous] == ([pointer.previous] if pointer.previous else [])
    state = life.deployment(t, a, waiting.id).state
    if state is DeploymentState.PROMOTING:  # the approval won; no slot changes yet
        assert (pointer.live, pointer.previous) == (before.live, before.previous)
    else:  # the rollback won; the deployment still waits
        assert state is DeploymentState.AWAITING_APPROVAL
        assert (pointer.live, pointer.previous) == (before.previous, before.live)


def test_self_approval_is_refused_in_the_transaction(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository],
    agent: Agent,
    owner: str,
    workspace: str,
) -> None:
    """Even if the service-level check is skipped (approval switched on between the
    check and the write), the approval transaction refuses a self-approval."""
    _, life, workspaces = repos
    other = str(uuid.uuid4())
    invite = workspaces.create_invite(workspace, "o@example.com", Role.OWNER, owner)
    workspaces.accept_invite(workspace, invite.id, other, "o@example.com")
    life.create_version(agent, expected_revision=1, actor=owner)
    waiting = life.start_deployment(workspace, agent.id, 1, actor=owner)
    life.mark_built(workspace, agent.id, waiting.id, manifest())
    workspaces.set_require_approval(workspace, True, actor=owner)

    with pytest.raises(LifecycleChangedError):
        life.approve(workspace, agent.id, waiting.id, approver=owner)

    approved = life.approve(workspace, agent.id, waiting.id, approver=other)
    assert (approved.state, approved.self_approved) == (DeploymentState.PROMOTING, False)


def test_version_refuses_a_changed_draft(
    repos: tuple[AgentRepository, LifecycleRepository, WorkspaceRepository],
    agent: Agent,
    owner: str,
) -> None:
    agents, life, _ = repos
    agents.replace(agent.tenant_id, agent.id, make_spec(name="Edited"), expected_revision=1)

    with pytest.raises(LifecycleChangedError):
        life.create_version(agent, expected_revision=1, actor=owner)
    assert life.versions(agent.tenant_id, agent.id, limit=10) == []
