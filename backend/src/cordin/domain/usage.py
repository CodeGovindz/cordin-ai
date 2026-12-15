"""Usage metering and budgets (Task 6, ADR-0006).

Money is held as whole micro-dollars (millionths of a US dollar) so sums are exact.
Costs are estimates from the capability registry's prices; the AWS bill stays the
authority.

Every run is charged to three monthly budgets at once: the platform (protects the AWS
bill), the user who started it (across all their workspaces), and the workspace. Before
a run starts, its worst-case cost is reserved in all three; when it ends, the reservation
is replaced by the actual (or, if unknown, the reserved) cost.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

MICRO_PER_USD: Final = 1_000_000
# A reservation outlives its run's timeout by this much, then stops counting. A server
# that dies mid-run therefore cannot hold budget or run slots forever.
LEASE_GRACE: Final = timedelta(seconds=60)
# Monthly usage records are kept 13 months after their month ends (ADR-0005).
USAGE_RETENTION: Final = timedelta(days=396)


def usd_to_micro(value: Decimal) -> int:
    return int(value * MICRO_PER_USD)


def month_of(moment: datetime) -> str:
    """The calendar month (UTC) a run is charged to, e.g. "2026-12"."""
    return moment.astimezone(UTC).strftime("%Y-%m")


def month_end(month: str) -> datetime:
    year, mon = (int(part) for part in month.split("-"))
    return datetime(year + mon // 12, mon % 12 + 1, 1, tzinfo=UTC)


class Scope(StrEnum):
    PLATFORM = "platform"
    USER = "user"
    WORKSPACE = "workspace"


@dataclass(frozen=True, slots=True)
class UsageLimits:
    platform_monthly_micro_usd: int
    user_monthly_micro_usd: int
    workspace_monthly_micro_usd: int
    max_active_runs_per_user: int
    max_active_runs_per_workspace: int
    run_starts_per_minute_per_user: int


@dataclass(frozen=True, slots=True)
class Reservation:
    """Budget held for one run until it is settled or `expires_at` passes."""

    run_id: str
    month: str
    tenant_id: str
    user_sub: str
    amount_micro_usd: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class MonthlyUsage:
    scope: Scope
    month: str
    spent_micro_usd: int
    reserved_micro_usd: int  # live reservations only
    active_runs: int
    runs: int
    input_tokens: int
    output_tokens: int
    budget_micro_usd: int

    @property
    def remaining_micro_usd(self) -> int:
        return max(0, self.budget_micro_usd - self.spent_micro_usd - self.reserved_micro_usd)
