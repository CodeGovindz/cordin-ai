"""Catalog connectors turned on in a workspace, and the versions that pin them (Task 10b).
Key layout in `table.py`. Every change writes its audit entry in the same transaction."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.audit import AuditAction, AuditEvent
from cordin.domain.connectors import Pin
from cordin.domain.lifecycle import PinnedTool
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    CATALOG_SK_PREFIX,
    PIN_SK_PREFIX,
    PK,
    SK,
    catalog_pins_pk,
    catalog_sk,
    pin_sk,
    tenant_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

_CANCELLED: Final = ("TransactionCanceledException", "ConditionalCheckFailedException")


class CatalogNotEnabledError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("This connector is not turned on in this workspace.")


class CatalogChangedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("The workspace's connectors changed meanwhile. Reload and try again.")


@dataclass(frozen=True, slots=True)
class Enablement:
    catalog_id: str
    enabled_by: str
    enabled_at: datetime
    pin_count: int = 0  # versions that ever pinned it while it was on


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


class CatalogRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    def _key(self, tenant_id: str, catalog_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(tenant_pk(tenant_id)), SK: _s(catalog_sk(catalog_id))}

    def _transact(self, items: list["TransactWriteItemTypeDef"]) -> None:
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _CANCELLED:
                raise CatalogChangedError() from None
            raise

    def _audit(
        self, tenant_id: str, action: AuditAction, actor: str, catalog_id: str
    ) -> "TransactWriteItemTypeDef":
        return audit_put(
            self._table,
            AuditEvent(
                workspace_id=tenant_id,
                action=action,
                actor=actor,
                target=catalog_id,
                at=self._clock(),
                details={},
            ),
        )

    # ------------------------------------------------------------------ enablement

    def enabled(self, tenant_id: str) -> dict[str, Enablement]:
        resp = self._client.query(
            TableName=self._table,
            KeyConditionExpression="#pk = :pk AND begins_with(#sk, :prefix)",
            ExpressionAttributeNames={"#pk": PK, "#sk": SK},
            ExpressionAttributeValues={
                ":pk": _s(tenant_pk(tenant_id)),
                ":prefix": _s(CATALOG_SK_PREFIX),
            },
            ConsistentRead=True,
        )
        found = (
            Enablement(
                catalog_id=i["catalog_id"]["S"],
                enabled_by=i["enabled_by"]["S"],
                enabled_at=datetime.fromisoformat(i["enabled_at"]["S"]),
                pin_count=int(i.get("pin_count", {}).get("N", "0")),
            )
            for i in resp.get("Items", [])
        )
        return {e.catalog_id: e for e in found}

    def enable(self, tenant_id: str, catalog_id: str, *, actor: str) -> None:
        """Idempotent: turning on a connector that is on changes nothing."""
        if catalog_id in self.enabled(tenant_id):
            return
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            **self._key(tenant_id, catalog_id),
                            "entity": _s("catalog_enabled"),
                            "catalog_id": _s(catalog_id),
                            "enabled_by": _s(actor),
                            "enabled_at": _s(self._clock().isoformat()),
                        },
                        "ConditionExpression": "attribute_not_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                    }
                },
                self._audit(tenant_id, AuditAction.CATALOG_ENABLED, actor, catalog_id),
            ]
        )

    def disable(self, tenant_id: str, catalog_id: str, *, actor: str, pins_seen: int) -> None:
        """Turn it off, unless a version pinned it since the caller counted `pins_seen`
        pins (then 409: the caller checks again)."""
        condition = (
            "attribute_exists(#pk) AND (attribute_not_exists(pin_count) OR pin_count = :seen)"
        )
        self._transact(
            [
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, catalog_id),
                        "ConditionExpression": condition,
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {":seen": {"N": str(pins_seen)}},
                    }
                },
                self._audit(tenant_id, AuditAction.CATALOG_DISABLED, actor, catalog_id),
            ]
        )

    # ------------------------------------------------------------------ pins

    def pins(self, tenant_id: str, catalog_id: str) -> list[Pin]:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(catalog_pins_pk(tenant_id, catalog_id)),
                ":prefix": _s(PIN_SK_PREFIX),
            },
            "ConsistentRead": True,
        }
        found: list[Pin] = []
        while True:
            resp = self._client.query(**params)
            found += [
                Pin(
                    agent_id=i["agent_id"]["S"],
                    version=int(i["version"]["N"]),
                    revision=int(i["revision"]["N"]),
                )
                for i in resp.get("Items", [])
            ]
            if "LastEvaluatedKey" not in resp:
                return found
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def pin_items(
        self, tenant_id: str, agent_id: str, version: int, pinned: Sequence[PinnedTool]
    ) -> list["TransactWriteItemTypeDef"]:
        """For `LifecycleRepository.create_version`'s transaction: each pinned catalog
        connector is still on in the workspace, and the pin is recorded."""
        items: list[TransactWriteItemTypeDef] = []
        for tool in pinned:
            # Counting pins on the enablement lets `disable` refuse to run if a version
            # pinned the connector after the in-use check read the pins.
            items.append(
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, tool.connector_id),
                        "UpdateExpression": "ADD pin_count :one",
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                }
            )
            items.append(
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            PK: _s(catalog_pins_pk(tenant_id, tool.connector_id)),
                            SK: _s(pin_sk(agent_id, version)),
                            "entity": _s("catalog_pin"),
                            "agent_id": _s(agent_id),
                            "version": {"N": str(version)},
                            "revision": {"N": str(tool.revision)},
                        },
                    }
                }
            )
        return items

    def delete_pin(self, tenant_id: str, catalog_id: str, agent_id: str, version: int) -> None:
        self._client.delete_item(
            TableName=self._table,
            Key={
                PK: _s(catalog_pins_pk(tenant_id, catalog_id)),
                SK: _s(pin_sk(agent_id, version)),
            },
        )
