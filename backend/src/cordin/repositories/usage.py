"""Usage meters, budgets and run-start limits (ADR-0006). Key layout in `table.py`.

Each month item (platform, user, workspace) holds the settled spend, token totals, the
number of settled runs, the live reservations (`leases`: run ID -> amount and expiry)
and a `version`.

Starting a run is optimistic. Read the three month items in one consistent
TransactGetItems, ignore expired leases, check every budget and active-run limit, then
write all three (with the new lease) in one transaction conditioned on each item's
version, together with the caller's per-minute start counter. If a concurrent start or
settlement changed an item in between, the transaction is cancelled and the check runs
again on fresh data, at most `_MAX_ATTEMPTS` times. Expired leases are dropped by that
same write, so nothing has to sweep them.

Settling removes the lease and adds the cost in one transaction without a version
condition, so it never loses to a start; a start that read before it simply retries.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ServiceBusyError, TooManyRequestsError
from cordin.domain.audit import AuditAction, AuditEvent
from cordin.domain.usage import (
    USAGE_RETENTION,
    MonthlyUsage,
    Reservation,
    Scope,
    UsageLimits,
    month_end,
)
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    BUDGET_SK,
    PK,
    SK,
    TTL_ATTRIBUTE,
    platform_pk,
    rate_sk,
    tenant_pk,
    usage_sk,
    user_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        TransactWriteItemTypeDef,
    )

logger = logging.getLogger("cordin.repositories.usage")

_MAX_ATTEMPTS: Final = 5
_RETRYABLE: Final = frozenset({"ConditionalCheckFailed", "TransactionConflict"})
_ACTIVE_RUNS_RETRY_SECONDS: Final = 10
_RATE_ITEM_TTL: Final = timedelta(minutes=2)
_NAMES: Final = {
    "#leases": "leases",
    "#v": "version",
    "#spent": "spent_micro_usd",
    "#runs": "runs",
    "#in": "input_tokens",
    "#out": "output_tokens",
    "#ttl": TTL_ATTRIBUTE,
}
_MESSAGES: Final = {
    Scope.PLATFORM: "The service has reached its monthly usage limit. Try again next month.",
    Scope.USER: "You have reached your monthly usage limit.",
    Scope.WORKSPACE: "This workspace has reached its monthly budget.",
}

Key = dict[str, "AttributeValueTypeDef"]


class BudgetExceededError(TooManyRequestsError):
    code = "budget_exceeded"

    def __init__(self, scope: Scope) -> None:
        super().__init__(_MESSAGES[scope])
        self.scope = scope


class TooManyActiveRunsError(TooManyRequestsError):
    code = "too_many_active_runs"

    def __init__(self, scope: Scope) -> None:
        who = "You have" if scope is Scope.USER else "This workspace has"
        super().__init__(
            f"{who} too many runs in progress. Wait for one to finish.",
            headers={"Retry-After": str(_ACTIVE_RUNS_RETRY_SECONDS)},
        )
        self.scope = scope


class RunStartRateError(TooManyRequestsError):
    code = "rate_limited"

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(
            "Too many runs started in the last minute.",
            headers={"Retry-After": str(retry_after_seconds)},
        )


class UsageBusyError(ServiceBusyError):
    def __init__(self) -> None:
        super().__init__("Usage is being updated by other requests. Try again.")


@dataclass
class _Meter:
    scope: Scope
    key: Key
    version: int = 0
    spent: int = 0
    runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    leases: dict[str, tuple[int, int]] = field(default_factory=dict)  # run -> (amount, exp)

    @property
    def reserved(self) -> int:
        return sum(amount for amount, _ in self.leases.values())


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


def _int(item: dict[str, Any], name: str) -> int:
    return int(item[name]["N"]) if name in item else 0


def _cancellation_codes(exc: ClientError) -> list[str] | None:
    if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return None
    reasons: list[dict[str, Any]] = exc.response.get("CancellationReasons", [])  # type: ignore[assignment]
    return [str(r.get("Code", "None")) for r in reasons]


class UsageRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, platform_id: str = "cordin"
    ) -> None:
        self._client = client
        self._table = table_name
        # One platform meter per deployment. Tests use their own ID to stay independent.
        self._platform_id = platform_id

    # ------------------------------------------------------------------ keys

    def _month_keys(self, month: str, tenant_id: str, user_sub: str) -> dict[Scope, Key]:
        sk: AttributeValueTypeDef = {"S": usage_sk(month)}
        return {
            Scope.PLATFORM: {PK: {"S": platform_pk(self._platform_id)}, SK: sk},
            Scope.USER: {PK: {"S": user_pk(user_sub)}, SK: sk},
            Scope.WORKSPACE: {PK: {"S": tenant_pk(tenant_id)}, SK: sk},
        }

    @staticmethod
    def _budget_key(tenant_id: str) -> Key:
        return {PK: {"S": tenant_pk(tenant_id)}, SK: {"S": BUDGET_SK}}

    # ------------------------------------------------------------------ reads

    def _read(self, keys: list[Key]) -> list[dict[str, Any] | None]:
        resp = self._client.transact_get_items(
            TransactItems=[{"Get": {"TableName": self._table, "Key": k}} for k in keys]
        )
        return [r.get("Item") for r in resp["Responses"]]

    @staticmethod
    def _meter(scope: Scope, key: Key, item: dict[str, Any] | None, now: datetime) -> _Meter:
        meter = _Meter(scope, key)
        if item is None:
            return meter
        now_epoch = int(now.timestamp())
        meter.version = _int(item, "version")
        meter.spent = _int(item, "spent_micro_usd")
        meter.runs = _int(item, "runs")
        meter.input_tokens = _int(item, "input_tokens")
        meter.output_tokens = _int(item, "output_tokens")
        for run_id, lease in item.get("leases", {}).get("M", {}).items():
            amount, expires = int(lease["M"]["amount"]["N"]), int(lease["M"]["expires"]["N"])
            if expires > now_epoch:
                meter.leases[run_id] = (amount, expires)
        return meter

    @staticmethod
    def _workspace_budget(item: dict[str, Any] | None, limits: UsageLimits) -> int:
        default = limits.workspace_monthly_micro_usd
        if item is None or "monthly_micro_usd" not in item:
            return default
        return min(default, int(item["monthly_micro_usd"]["N"]))

    def month(
        self, tenant_id: str, user_sub: str, month: str, limits: UsageLimits, now: datetime
    ) -> dict[Scope, MonthlyUsage]:
        """This month's usage for a workspace and for the calling user."""
        keys = self._month_keys(month, tenant_id, user_sub)
        ws_item, user_item, budget_item = self._read(
            [keys[Scope.WORKSPACE], keys[Scope.USER], self._budget_key(tenant_id)]
        )
        budgets = {
            Scope.WORKSPACE: self._workspace_budget(budget_item, limits),
            Scope.USER: limits.user_monthly_micro_usd,
        }
        result: dict[Scope, MonthlyUsage] = {}
        for scope, item in ((Scope.WORKSPACE, ws_item), (Scope.USER, user_item)):
            m = self._meter(scope, keys[scope], item, now)
            result[scope] = MonthlyUsage(
                scope=scope,
                month=month,
                spent_micro_usd=m.spent,
                reserved_micro_usd=m.reserved,
                active_runs=len(m.leases),
                runs=m.runs,
                input_tokens=m.input_tokens,
                output_tokens=m.output_tokens,
                budget_micro_usd=budgets[scope],
            )
        return result

    def workspace_budget(self, tenant_id: str, limits: UsageLimits) -> int:
        resp = self._client.get_item(
            TableName=self._table, Key=self._budget_key(tenant_id), ConsistentRead=True
        )
        return self._workspace_budget(resp.get("Item"), limits)

    def set_workspace_budget(
        self, tenant_id: str, monthly_micro_usd: int | None, *, actor: str, at: datetime
    ) -> None:
        """Store an owner's lower budget, or `None` to go back to the default. Audited in
        the same transaction (ADR-0005)."""
        change: TransactWriteItemTypeDef
        if monthly_micro_usd is None:
            change = {"Delete": {"TableName": self._table, "Key": self._budget_key(tenant_id)}}
        else:
            change = {
                "Put": {
                    "TableName": self._table,
                    "Item": {
                        **self._budget_key(tenant_id),
                        "entity": {"S": "budget"},
                        "monthly_micro_usd": _n(monthly_micro_usd),
                    },
                }
            }
        audit = audit_put(
            self._table,
            AuditEvent(
                workspace_id=tenant_id,
                action=AuditAction.BUDGET_CHANGED,
                actor=actor,
                target=tenant_id,
                at=at,
                details={"monthly_micro_usd": monthly_micro_usd},
            ),
        )
        self._client.transact_write_items(TransactItems=[change, audit])

    # ------------------------------------------------------------------ start a run

    def acquire(self, res: Reservation, limits: UsageLimits, now: datetime) -> None:
        """Reserve budget and a run slot, or raise the reason the run may not start."""
        keys = self._month_keys(res.month, res.tenant_id, res.user_sub)
        for _ in range(_MAX_ATTEMPTS):
            *month_items, budget_item = self._read(
                [*keys.values(), self._budget_key(res.tenant_id)]
            )
            meters = {
                scope: self._meter(scope, keys[scope], item, now)
                for scope, item in zip(keys, month_items, strict=True)
            }
            budgets = {
                Scope.PLATFORM: limits.platform_monthly_micro_usd,
                Scope.USER: limits.user_monthly_micro_usd,
                Scope.WORKSPACE: self._workspace_budget(budget_item, limits),
            }
            for scope, meter in meters.items():
                if meter.spent + meter.reserved + res.amount_micro_usd > budgets[scope]:
                    raise BudgetExceededError(scope)
            if len(meters[Scope.USER].leases) >= limits.max_active_runs_per_user:
                raise TooManyActiveRunsError(Scope.USER)
            if len(meters[Scope.WORKSPACE].leases) >= limits.max_active_runs_per_workspace:
                raise TooManyActiveRunsError(Scope.WORKSPACE)

            writes = [self._lease_write(m, res) for m in meters.values()]
            writes.append(self._start_count_write(res.user_sub, now, limits))
            try:
                self._client.transact_write_items(TransactItems=writes)
                return
            except ClientError as exc:
                codes = _cancellation_codes(exc)
                if codes is None:
                    raise
                if codes[-1] == "ConditionalCheckFailed":
                    raise RunStartRateError(60 - int(now.timestamp()) % 60) from exc
                if not _RETRYABLE.intersection(codes[:-1]):
                    raise
                logger.info("usage changed during a run start; retrying")
        raise UsageBusyError

    def _lease_write(self, meter: _Meter, res: Reservation) -> "TransactWriteItemTypeDef":
        leases: dict[str, AttributeValueTypeDef] = {
            run_id: {"M": {"amount": _n(amount), "expires": _n(expires)}}
            for run_id, (amount, expires) in meter.leases.items()
        }
        leases[res.run_id] = {
            "M": {
                "amount": _n(res.amount_micro_usd),
                "expires": _n(int(res.expires_at.timestamp())),
            }
        }
        values: dict[str, AttributeValueTypeDef] = {
            ":leases": {"M": leases},
            ":next": _n(meter.version + 1),
            ":zero": _n(0),
            ":ttl": _n(int((month_end(res.month) + USAGE_RETENTION).timestamp())),
        }
        if meter.version == 0:
            condition = "attribute_not_exists(PK)"
        else:
            condition = "#v = :v"
            values[":v"] = _n(meter.version)
        return {
            "Update": {
                "TableName": self._table,
                "Key": meter.key,
                "UpdateExpression": (
                    "SET #leases = :leases, #v = :next, #ttl = if_not_exists(#ttl, :ttl), "
                    "#spent = if_not_exists(#spent, :zero), #runs = if_not_exists(#runs, :zero), "
                    "#in = if_not_exists(#in, :zero), #out = if_not_exists(#out, :zero)"
                ),
                "ConditionExpression": condition,
                "ExpressionAttributeNames": _NAMES,
                "ExpressionAttributeValues": values,
            }
        }

    def _start_count_write(
        self, user_sub: str, now: datetime, limits: UsageLimits
    ) -> "TransactWriteItemTypeDef":
        minute = int(now.timestamp()) // 60
        return {
            "Update": {
                "TableName": self._table,
                "Key": {PK: {"S": user_pk(user_sub)}, SK: {"S": rate_sk(minute)}},
                "UpdateExpression": "SET #ttl = :ttl ADD #count :one",
                "ConditionExpression": "attribute_not_exists(#count) OR #count < :limit",
                "ExpressionAttributeNames": {"#count": "starts", "#ttl": TTL_ATTRIBUTE},
                "ExpressionAttributeValues": {
                    ":one": _n(1),
                    ":limit": _n(limits.run_starts_per_minute_per_user),
                    ":ttl": _n(int((now + _RATE_ITEM_TTL).timestamp())),
                },
            }
        }

    # ------------------------------------------------------------------ end a run

    def settle(
        self,
        res: Reservation,
        *,
        cost_micro_usd: int,
        input_tokens: int,
        output_tokens: int,
        count_run: bool = True,
    ) -> None:
        """Replace the reservation with what the run cost. `count_run=False` releases a
        reservation for a run that never started."""
        values: dict[str, AttributeValueTypeDef] = {
            ":cost": _n(cost_micro_usd),
            ":runs": _n(1 if count_run else 0),
            ":in": _n(input_tokens),
            ":out": _n(output_tokens),
            ":one": _n(1),
        }
        writes: list[TransactWriteItemTypeDef] = [
            {
                "Update": {
                    "TableName": self._table,
                    "Key": key,
                    "UpdateExpression": (
                        "REMOVE #leases.#run "
                        "ADD #spent :cost, #runs :runs, #in :in, #out :out, #v :one"
                    ),
                    "ConditionExpression": "attribute_exists(PK)",
                    "ExpressionAttributeNames": {
                        **{k: v for k, v in _NAMES.items() if k != "#ttl"},
                        "#run": res.run_id,
                    },
                    "ExpressionAttributeValues": values,
                }
            }
            for key in self._month_keys(res.month, res.tenant_id, res.user_sub).values()
        ]
        for _ in range(_MAX_ATTEMPTS):
            try:
                self._client.transact_write_items(TransactItems=writes)
                return
            except ClientError as exc:
                codes = _cancellation_codes(exc)
                if codes is None or "TransactionConflict" not in codes:
                    raise
                logger.info("usage changed during a settlement; retrying")
        raise UsageBusyError
