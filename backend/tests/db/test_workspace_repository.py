"""WorkspaceRepository against DynamoDB Local: the rules that must hold under concurrency."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cordin.domain.workspaces import MAX_MEMBERS, Role
from cordin.repositories.workspaces import (
    AlreadyMemberError,
    ConcurrentChangeError,
    InviteNotFoundError,
    LastOwnerError,
    WorkspaceFullError,
    WorkspaceRepository,
)
from tests.support.dynamodb import TABLE, LocalDynamo


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def repo(dynamodb_local: LocalDynamo, clock: Clock) -> WorkspaceRepository:
    return WorkspaceRepository(dynamodb_local.client, TABLE, clock=clock)


def sub() -> str:
    return str(uuid.uuid4())


def join(repo: WorkspaceRepository, ws: str, user: str, role: Role, owner: str) -> None:
    email = f"{user[:8]}@example.com"
    invite = repo.create_invite(ws, email, role, owner)
    repo.accept_invite(ws, invite.id, user, email)


# ----------------------------------------------------------------- default workspace


def test_ensure_default_is_idempotent(repo: WorkspaceRepository) -> None:
    user = sub()
    first = repo.ensure_default(user, "a@example.com", "My workspace")

    assert repo.ensure_default(user, "a@example.com", "My workspace") == first
    assert [m.workspace_id for m in repo.for_user(user)] == [first]
    member = repo.membership(first, user)
    assert member is not None
    assert member.role is Role.OWNER


def test_concurrent_first_sign_ins_create_one_workspace(repo: WorkspaceRepository) -> None:
    user = sub()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = set(pool.map(lambda _: repo.ensure_default(user, None, "My workspace"), range(6)))

    assert len(results) == 1
    assert len(repo.for_user(user)) == 1


# ----------------------------------------------------------------- owners


def test_last_owner_cannot_leave_or_be_demoted(repo: WorkspaceRepository) -> None:
    owner = sub()
    ws = repo.create(owner, None, "Acme").id

    with pytest.raises(LastOwnerError):
        repo.change_role(ws, owner, Role.BUILDER, actor=owner)
    with pytest.raises(LastOwnerError):
        repo.remove(ws, owner, actor=owner)
    workspace = repo.get(ws)
    assert workspace is not None
    assert (workspace.owner_count, workspace.member_count) == (1, 1)


def test_two_owners_demoting_each_other_at_once_leave_one_owner(
    repo: WorkspaceRepository,
) -> None:
    a, b = sub(), sub()
    ws = repo.create(a, None, "Acme").id
    join(repo, ws, b, Role.OWNER, a)

    def demote(user: str) -> str:
        try:
            repo.change_role(ws, user, Role.VIEWER, actor=user)
        except (LastOwnerError, ConcurrentChangeError):
            return "refused"
        return "demoted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(demote, [a, b]))

    assert outcomes == ["demoted", "refused"]
    owners = [m for m in repo.members(ws) if m.role is Role.OWNER]
    assert len(owners) == 1
    workspace = repo.get(ws)
    assert workspace is not None
    assert workspace.owner_count == 1


def test_owner_can_leave_once_another_owner_exists(repo: WorkspaceRepository) -> None:
    a, b = sub(), sub()
    ws = repo.create(a, None, "Acme").id
    join(repo, ws, b, Role.BUILDER, a)
    repo.change_role(ws, b, Role.OWNER, actor=a)

    repo.remove(ws, a, actor=a)

    assert repo.membership(ws, a) is None
    assert ws not in [m.workspace_id for m in repo.for_user(a)]  # both copies removed
    workspace = repo.get(ws)
    assert workspace is not None
    assert (workspace.owner_count, workspace.member_count) == (1, 1)


# ----------------------------------------------------------------- invites


def test_invite_is_accepted_once_by_the_invited_address(repo: WorkspaceRepository) -> None:
    owner, invitee = sub(), sub()
    ws = repo.create(owner, None, "Acme").id
    invite = repo.create_invite(ws, "New.Person@Example.com", Role.BUILDER, owner)

    assert invite.email == "new.person@example.com"
    assert [i.id for i in repo.invites_for("NEW.PERSON@example.com")] == [invite.id]
    with pytest.raises(InviteNotFoundError):
        repo.accept_invite(ws, invite.id, invitee, "someone.else@example.com")

    member = repo.accept_invite(ws, invite.id, invitee, "new.person@example.com")

    assert member.role is Role.BUILDER
    assert repo.invites(ws) == []
    assert repo.invites_for("new.person@example.com") == []
    with pytest.raises(InviteNotFoundError):
        repo.accept_invite(ws, invite.id, invitee, "new.person@example.com")


def test_expired_invite_cannot_be_used(repo: WorkspaceRepository, clock: Clock) -> None:
    owner = sub()
    ws = repo.create(owner, None, "Acme").id
    invite = repo.create_invite(ws, "late@example.com", Role.VIEWER, owner)
    clock.now += timedelta(days=7, seconds=1)

    assert repo.invites_for("late@example.com") == []
    with pytest.raises(InviteNotFoundError):
        repo.accept_invite(ws, invite.id, sub(), "late@example.com")


def test_member_cannot_join_twice(repo: WorkspaceRepository) -> None:
    owner, user = sub(), sub()
    ws = repo.create(owner, None, "Acme").id
    join(repo, ws, user, Role.VIEWER, owner)
    second = repo.create_invite(ws, f"{user[:8]}@example.com", Role.OWNER, owner)

    with pytest.raises(AlreadyMemberError):
        repo.accept_invite(ws, second.id, user, f"{user[:8]}@example.com")


def test_workspace_member_limit(repo: WorkspaceRepository) -> None:
    owner = sub()
    ws = repo.create(owner, None, "Acme").id
    for _ in range(MAX_MEMBERS - 1):
        join(repo, ws, sub(), Role.VIEWER, owner)
    extra = repo.create_invite(ws, "one-too-many@example.com", Role.VIEWER, owner)

    with pytest.raises(WorkspaceFullError):
        repo.accept_invite(ws, extra.id, sub(), "one-too-many@example.com")
    workspace = repo.get(ws)
    assert workspace is not None
    assert workspace.member_count == MAX_MEMBERS


def test_revoked_invite_is_gone_for_both_sides(repo: WorkspaceRepository) -> None:
    owner = sub()
    ws = repo.create(owner, None, "Acme").id
    invite = repo.create_invite(ws, "x@example.com", Role.VIEWER, owner)

    repo.revoke_invite(ws, invite.id, actor=owner)

    assert repo.invites(ws) == []
    assert repo.invites_for("x@example.com") == []


# ----------------------------------------------------------------- isolation (property)


@settings(
    max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    plan=st.lists(
        st.tuples(st.integers(0, 2), st.integers(0, 3), st.sampled_from(list(Role))),
        min_size=1,
        max_size=10,
    )
)
def test_memberships_are_seen_only_where_they_belong(
    repo: WorkspaceRepository, plan: list[tuple[int, int, Role]]
) -> None:
    owners = [sub() for _ in range(3)]
    workspaces = [repo.create(o, None, f"W{i}").id for i, o in enumerate(owners)]
    users = [sub() for _ in range(4)]
    expected: dict[str, dict[str, Role]] = {
        ws: {o: Role.OWNER} for ws, o in zip(workspaces, owners, strict=True)
    }
    for w, u, role in plan:
        ws, user = workspaces[w], users[u]
        if user in expected[ws]:
            continue
        join(repo, ws, user, role, owners[w])
        expected[ws][user] = role

    for ws, members in expected.items():
        assert {m.user_sub: m.role for m in repo.members(ws)} == members
    for user in users + owners:
        mine = {m.workspace_id: m.role for m in repo.for_user(user)}
        assert mine == {ws: m[user] for ws, m in expected.items() if user in m}
