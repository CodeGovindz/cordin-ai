"""UsageRepository against DynamoDB Local: budgets, run slots, start rate (ADR-0006)."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from cordin.domain.runs import new_run_id
from cordin.domain.usage import MonthlyUsage, Reservation, Scope, month_of
from cordin.repositories.usage import (
    BudgetExceededError,
    RunStartRateError,
    TooManyActiveRunsError,
    UsageRepository,
)
from tests.support.dynamodb import TABLE, LocalDynamo
from tests.support.usage import LIMITS

NOW = datetime(2026, 12, 15, 12, 0, 30, tzinfo=UTC)


@pytest.fixture
def repo(dynamodb_local: LocalDynamo) -> UsageRepository:
    return UsageRepository(dynamodb_local.client, TABLE, platform_id=uuid.uuid4().hex)


@pytest.fixture
def user() -> str:
    return str(uuid.uuid4())


def reservation(
    tenant: str, user: str, amount: int = 100_000, *, now: datetime = NOW, ttl: int = 300
) -> Reservation:
    return Reservation(
        run_id=new_run_id(),
        month=month_of(now),
        tenant_id=tenant,
        user_sub=user,
        amount_micro_usd=amount,
        expires_at=now + timedelta(seconds=ttl),
    )


def usage(
    repo: UsageRepository, tenant: str, user: str, now: datetime = NOW
) -> dict[Scope, MonthlyUsage]:
    return repo.month(tenant, user, month_of(now), LIMITS, now)


def test_acquire_reserves_and_settle_charges(
    repo: UsageRepository, tenant_id: str, user: str
) -> None:
    res = reservation(tenant_id, user, 100_000)

    repo.acquire(res, LIMITS, NOW)
    held = usage(repo, tenant_id, user)[Scope.WORKSPACE]
    assert (held.reserved_micro_usd, held.active_runs, held.spent_micro_usd) == (100_000, 1, 0)

    repo.settle(res, cost_micro_usd=605, input_tokens=1_000, output_tokens=100)
    for scope in (Scope.WORKSPACE, Scope.USER):
        done = usage(repo, tenant_id, user)[scope]
        assert (done.spent_micro_usd, done.reserved_micro_usd, done.active_runs) == (605, 0, 0)
        assert (done.runs, done.input_tokens, done.output_tokens) == (1, 1_000, 100)


def test_workspace_budget_is_enforced(repo: UsageRepository, tenant_id: str, user: str) -> None:
    repo.acquire(reservation(tenant_id, user, 600_000), LIMITS, NOW)

    with pytest.raises(BudgetExceededError) as err:
        repo.acquire(reservation(tenant_id, user, 500_000), LIMITS, NOW)

    assert err.value.scope is Scope.WORKSPACE
    assert err.value.status_code == 429


def test_user_budget_spans_workspaces(repo: UsageRepository, user: str) -> None:
    """Twenty workspaces at $1 each must not give one person $20 a month."""
    for _ in range(2):
        res = reservation(f"t-{uuid.uuid4().hex[:16]}", user, 900_000)
        repo.acquire(res, LIMITS, NOW)
        repo.settle(res, cost_micro_usd=900_000, input_tokens=0, output_tokens=0)

    with pytest.raises(BudgetExceededError) as err:
        repo.acquire(reservation(f"t-{uuid.uuid4().hex[:16]}", user, 300_000), LIMITS, NOW)

    assert err.value.scope is Scope.USER


def test_platform_budget_spans_users(repo: UsageRepository) -> None:
    limits = replace(LIMITS, platform_monthly_micro_usd=1_500_000)
    res = reservation(f"t-{uuid.uuid4().hex[:16]}", str(uuid.uuid4()), 900_000)
    repo.acquire(res, limits, NOW)
    repo.settle(res, cost_micro_usd=900_000, input_tokens=0, output_tokens=0)

    with pytest.raises(BudgetExceededError) as err:
        repo.acquire(
            reservation(f"t-{uuid.uuid4().hex[:16]}", str(uuid.uuid4()), 700_000), limits, NOW
        )

    assert err.value.scope is Scope.PLATFORM


def test_owner_budget_lowers_but_never_raises_the_default(
    repo: UsageRepository, tenant_id: str, user: str
) -> None:
    repo.set_workspace_budget(tenant_id, 200_000, actor=user, at=NOW)
    assert repo.workspace_budget(tenant_id, LIMITS) == 200_000
    with pytest.raises(BudgetExceededError):
        repo.acquire(reservation(tenant_id, user, 250_000), LIMITS, NOW)

    # A stored value above the default (say, the default was lowered later) is capped.
    repo.set_workspace_budget(tenant_id, 5_000_000, actor=user, at=NOW)
    assert repo.workspace_budget(tenant_id, LIMITS) == LIMITS.workspace_monthly_micro_usd

    repo.set_workspace_budget(tenant_id, None, actor=user, at=NOW)
    assert repo.workspace_budget(tenant_id, LIMITS) == LIMITS.workspace_monthly_micro_usd


def test_active_run_limits(repo: UsageRepository, tenant_id: str) -> None:
    alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
    for _ in range(LIMITS.max_active_runs_per_user):
        repo.acquire(reservation(tenant_id, alice, 1_000), LIMITS, NOW)

    with pytest.raises(TooManyActiveRunsError) as err:
        repo.acquire(reservation(tenant_id, alice, 1_000), LIMITS, NOW)
    assert err.value.scope is Scope.USER
    assert err.value.headers["Retry-After"] == "10"

    limits = replace(LIMITS, max_active_runs_per_workspace=3)
    repo.acquire(reservation(tenant_id, bob, 1_000), limits, NOW)
    with pytest.raises(TooManyActiveRunsError) as err:
        repo.acquire(reservation(tenant_id, bob, 1_000), limits, NOW)
    assert err.value.scope is Scope.WORKSPACE


def test_expired_reservations_stop_counting(
    repo: UsageRepository, tenant_id: str, user: str
) -> None:
    """A server that died mid-run must not hold budget or run slots forever."""
    for _ in range(LIMITS.max_active_runs_per_user):
        repo.acquire(reservation(tenant_id, user, 400_000, ttl=60), LIMITS, NOW)

    later = NOW + timedelta(seconds=61)
    held = usage(repo, tenant_id, user, later)[Scope.WORKSPACE]
    assert (held.active_runs, held.reserved_micro_usd) == (0, 0)
    repo.acquire(reservation(tenant_id, user, 900_000, now=later), LIMITS, later)

    # The expired leases were dropped by that write, not just ignored.
    item = repo._client.get_item(
        TableName=TABLE,
        Key=repo._month_keys(month_of(NOW), tenant_id, user)[Scope.WORKSPACE],
    )["Item"]
    assert len(item["leases"]["M"]) == 1


def test_settling_an_expired_reservation_still_charges(
    repo: UsageRepository, tenant_id: str, user: str
) -> None:
    late = reservation(tenant_id, user, 300_000, ttl=60)
    repo.acquire(late, LIMITS, NOW)
    after = NOW + timedelta(seconds=120)
    repo.acquire(reservation(tenant_id, user, 1_000, now=after), LIMITS, after)  # prunes it

    repo.settle(late, cost_micro_usd=250_000, input_tokens=10, output_tokens=10)

    assert usage(repo, tenant_id, user, after)[Scope.WORKSPACE].spent_micro_usd == 250_000


def test_start_rate_limit(repo: UsageRepository, tenant_id: str, user: str) -> None:
    limits = replace(LIMITS, run_starts_per_minute_per_user=3, max_active_runs_per_user=50)
    for _ in range(3):
        repo.acquire(reservation(tenant_id, user, 1), limits, NOW)

    with pytest.raises(RunStartRateError) as err:
        repo.acquire(reservation(tenant_id, user, 1), limits, NOW)

    assert err.value.headers["Retry-After"] == "30"  # NOW is 30 s into its minute
    next_minute = NOW + timedelta(seconds=30)
    repo.acquire(reservation(tenant_id, user, 1, now=next_minute), limits, next_minute)


def test_refused_starts_do_not_use_up_the_rate(
    repo: UsageRepository, tenant_id: str, user: str
) -> None:
    limits = replace(LIMITS, run_starts_per_minute_per_user=2, max_active_runs_per_user=50)
    for _ in range(5):
        with pytest.raises(BudgetExceededError):
            repo.acquire(reservation(tenant_id, user, 10_000_000), limits, NOW)

    repo.acquire(reservation(tenant_id, user, 1), limits, NOW)
    repo.acquire(reservation(tenant_id, user, 1), limits, NOW)


def test_concurrent_starts_never_overcommit_the_budget(
    repo: UsageRepository, tenant_id: str
) -> None:
    """Eight users start at once against a workspace budget that fits three runs."""
    limits = replace(LIMITS, max_active_runs_per_workspace=50)
    users = [str(uuid.uuid4()) for _ in range(8)]

    def start(user: str) -> str:
        try:
            repo.acquire(reservation(tenant_id, user, 300_000), limits, NOW)
        except BudgetExceededError:
            return "refused"
        return "started"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(start, users))

    assert outcomes.count("started") == 3, outcomes
    held = repo.month(tenant_id, users[0], month_of(NOW), limits, NOW)[Scope.WORKSPACE]
    assert held.reserved_micro_usd == 900_000


def test_months_are_separate(repo: UsageRepository, tenant_id: str, user: str) -> None:
    res = reservation(tenant_id, user, 900_000)
    repo.acquire(res, LIMITS, NOW)
    repo.settle(res, cost_micro_usd=900_000, input_tokens=0, output_tokens=0)

    january = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    repo.acquire(reservation(tenant_id, user, 900_000, now=january), LIMITS, january)

    assert usage(repo, tenant_id, user, january)[Scope.WORKSPACE].spent_micro_usd == 0
