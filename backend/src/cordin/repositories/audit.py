"""Audit entries (PK = AUDIT#<ws>, SK = <ISO time>#<sequence>#<random>), newest first.

Writers never call this module to "log" after the fact: they add `audit_put(...)` to
the transaction that makes the change (ADR-0005), so both happen or neither does.
"""

import base64
import binascii
import itertools
import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from cordin.core.errors import AppError
from cordin.domain.audit import AUDIT_RETENTION, AuditAction, AuditEvent, DetailValue
from cordin.repositories.table import PK, SK, TTL_ATTRIBUTE, audit_pk

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

_SK_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+\+00:00#\d{12}#[0-9a-f]{8}$")
# Entries written in the same clock tick (15.6 ms on Windows) would otherwise sort by
# their random suffix. The counter keeps one process's entries in write order; entries
# from different processes in the same tick were concurrent anyway.
_sequence: Final = itertools.count()


class InvalidAuditCursorError(AppError):
    code = "invalid_cursor"

    def __init__(self) -> None:
        super().__init__("The pagination cursor is invalid.")


@dataclass(frozen=True, slots=True)
class AuditPage:
    items: list[AuditEvent]
    next_cursor: str | None


def _detail(value: DetailValue) -> "AttributeValueTypeDef":
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    return {"S": value}


def _undetail(attr: dict[str, Any]) -> DetailValue:
    if "NULL" in attr:
        return None
    if "BOOL" in attr:
        return bool(attr["BOOL"])
    if "N" in attr:
        return int(attr["N"])
    return str(attr["S"])


def audit_put(table: str, event: AuditEvent) -> "TransactWriteItemTypeDef":
    at = event.at.astimezone(UTC)
    return {
        "Put": {
            "TableName": table,
            "Item": {
                PK: {"S": audit_pk(event.workspace_id)},
                SK: {
                    "S": f"{at.isoformat()}#{next(_sequence) % 10**12:012d}#{secrets.token_hex(4)}"
                },
                "entity": {"S": "audit"},
                "action": {"S": event.action.value},
                "actor": {"S": event.actor},
                "target": {"S": event.target},
                "at": {"S": at.isoformat()},
                "details": {"M": {k: _detail(v) for k, v in event.details.items()}},
                TTL_ATTRIBUTE: {"N": str(int((at + AUDIT_RETENTION).timestamp()))},
            },
            "ConditionExpression": "attribute_not_exists(#pk)",
            "ExpressionAttributeNames": {"#pk": PK},
        }
    }


def _encode(sk: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"s": sk}).encode()).decode().rstrip("=")


def _decode(cursor: str) -> str:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise InvalidAuditCursorError from exc
    sk = data.get("s") if isinstance(data, dict) else None
    if not isinstance(sk, str) or not _SK_RE.fullmatch(sk):
        raise InvalidAuditCursorError
    return sk


class AuditRepository:
    def __init__(self, client: "DynamoDBClient", table_name: str) -> None:
        self._client = client
        self._table = table_name

    def list(self, workspace_id: str, *, limit: int, cursor: str | None = None) -> AuditPage:
        pk = audit_pk(workspace_id)
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk",
            "ExpressionAttributeNames": {"#pk": PK},
            "ExpressionAttributeValues": {":pk": {"S": pk}},
            "ScanIndexForward": False,
            "Limit": limit,
            "ConsistentRead": True,
        }
        if cursor is not None:
            # Only the sort key comes from the client; the partition is rebuilt here.
            params["ExclusiveStartKey"] = {PK: {"S": pk}, SK: {"S": _decode(cursor)}}
        resp = self._client.query(**params)
        items = [
            AuditEvent(
                workspace_id=workspace_id,
                action=AuditAction(i["action"]["S"]),
                actor=i["actor"]["S"],
                target=i["target"]["S"],
                at=datetime.fromisoformat(i["at"]["S"]),
                details={k: _undetail(v) for k, v in i.get("details", {}).get("M", {}).items()},
            )
            for i in resp.get("Items", [])
        ]
        last = resp.get("LastEvaluatedKey")
        return AuditPage(items=items, next_cursor=_encode(last[SK]["S"]) if last else None)
