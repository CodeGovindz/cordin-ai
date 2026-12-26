"""Connectors and their revisions (Task 10). Key layout in `table.py`.

- `TENANT#<ws>` / `CONNECTOR#<id>`: the connector; `current_revision` is the newest
  revision whose gateway target is ready, the one new agent versions pin.
- `TENANT#<ws>` / `CONNECTORS`: a counter, so the per-workspace limit holds under
  concurrent creates.
- `TENANT#<ws>#CONNECTOR#<id>` / `REV#<n>`: revisions, each with its schema.

Every change writes its audit entry in the same transaction (ADR-0005).
"""

import builtins
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.audit import AuditAction, AuditEvent, DetailValue
from cordin.domain.connectors import (
    MAX_CONNECTORS_PER_WORKSPACE,
    ApiKeyAuth,
    Connector,
    ConnectorKind,
    ConnectorRevision,
    CredentialLocation,
    Operation,
    Pin,
    RevisionStatus,
)
from cordin.domain.lifecycle import PinnedTool
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    CONNECTOR_COUNT_SK,
    CONNECTOR_SK_PREFIX,
    PIN_SK_PREFIX,
    PK,
    REVISION_SK_PREFIX,
    SK,
    connector_revisions_pk,
    connector_sk,
    pin_sk,
    revision_sk,
    tenant_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

_CANCELLED: Final = ("TransactionCanceledException", "ConditionalCheckFailedException")


class ConnectorNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Connector not found.")


class ConnectorLimitError(ConflictError):
    code = "limit_reached"

    def __init__(self) -> None:
        super().__init__(f"A workspace can have at most {MAX_CONNECTORS_PER_WORKSPACE} connectors.")


class ConnectorChangedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("The connector changed meanwhile. Reload and try again.")


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


def _opt(item: dict[str, Any], name: str) -> str | None:
    return item[name]["S"] if name in item else None


class ConnectorRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    # ------------------------------------------------------------------ keys and mapping

    @staticmethod
    def _key(tenant_id: str, connector_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(tenant_pk(tenant_id)), SK: _s(connector_sk(connector_id))}

    @staticmethod
    def _rev_key(
        tenant_id: str, connector_id: str, number: int
    ) -> dict[str, "AttributeValueTypeDef"]:
        return {
            PK: _s(connector_revisions_pk(tenant_id, connector_id)),
            SK: _s(revision_sk(number)),
        }

    @staticmethod
    def _counter_key(tenant_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(tenant_pk(tenant_id)), SK: _s(CONNECTOR_COUNT_SK)}

    @staticmethod
    def _connector_item(c: Connector) -> dict[str, "AttributeValueTypeDef"]:
        item: dict[str, AttributeValueTypeDef] = {
            "entity": _s("connector"),
            "connector_id": _s(c.id),
            "tenant_id": _s(c.tenant_id),
            "name": _s(c.name),
            "description": _s(c.description),
            "current_revision": _n(c.current_revision),
            "created_by": _s(c.created_by),
            "created_at": _s(c.created_at.isoformat()),
            "updated_at": _s(c.updated_at.isoformat()),
            "kind": _s(c.kind.value),
        }
        if c.auth is not None:
            item["auth_location"] = _s(c.auth.location.value)
            item["auth_parameter"] = _s(c.auth.parameter_name)
            if c.auth.prefix is not None:
                item["auth_prefix"] = _s(c.auth.prefix)
        return item

    @staticmethod
    def _connector(item: dict[str, Any]) -> Connector:
        auth = None
        if "auth_location" in item:
            auth = ApiKeyAuth(
                location=CredentialLocation(item["auth_location"]["S"]),
                parameter_name=item["auth_parameter"]["S"],
                prefix=_opt(item, "auth_prefix"),
            )
        return Connector(
            id=item["connector_id"]["S"],
            tenant_id=item["tenant_id"]["S"],
            name=item["name"]["S"],
            description=item["description"]["S"],
            auth=auth,
            current_revision=int(item["current_revision"]["N"]),
            created_by=item["created_by"]["S"],
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            updated_at=datetime.fromisoformat(item["updated_at"]["S"]),
            credential_provider_arn=_opt(item, "credential_provider_arn"),
            secret_arn=_opt(item, "secret_arn"),
            deleting=item.get("deleting", {}).get("BOOL", False),
            blocked_all=item.get("blocked_all", {}).get("BOOL", False),
            blocked_operations=tuple(sorted(item.get("blocked_operations", {}).get("SS", []))),
            # Connectors from before Task 11b have no kind: they are OpenAPI ones.
            kind=ConnectorKind(_opt(item, "kind") or ConnectorKind.OPENAPI.value),
            knowledge_base_id=_opt(item, "knowledge_base_id"),
            data_source_id=_opt(item, "data_source_id"),
        )

    @staticmethod
    def _revision_item(r: ConnectorRevision, schema: str) -> dict[str, "AttributeValueTypeDef"]:
        item: dict[str, AttributeValueTypeDef] = {
            "entity": _s("connector_revision"),
            "connector_id": _s(r.connector_id),
            "number": _n(r.number),
            "target_name": _s(r.target_name),
            "schema_sha256": _s(r.schema_sha256),
            "server_url": _s(r.server_url),
            "operations": {
                "L": [
                    {
                        "M": {
                            "operation_id": _s(o.operation_id),
                            "method": _s(o.method),
                            "path": _s(o.path),
                            "summary": _s(o.summary),
                            "has_response_schema": {"BOOL": o.has_response_schema},
                        }
                    }
                    for o in r.operations
                ]
            },
            "status": _s(r.status.value),
            "created_by": _s(r.created_by),
            "created_at": _s(r.created_at.isoformat()),
            "schema": _s(schema),
        }
        if r.web_hosts:
            item["web_hosts"] = {"L": [_s(h) for h in r.web_hosts]}
        return item

    @staticmethod
    def _revision(item: dict[str, Any]) -> ConnectorRevision:
        return ConnectorRevision(
            connector_id=item["connector_id"]["S"],
            number=int(item["number"]["N"]),
            target_name=item["target_name"]["S"],
            schema_sha256=item["schema_sha256"]["S"],
            server_url=item["server_url"]["S"],
            operations=tuple(
                Operation(
                    operation_id=o["M"]["operation_id"]["S"],
                    method=o["M"]["method"]["S"],
                    path=o["M"]["path"]["S"],
                    summary=o["M"]["summary"]["S"],
                    has_response_schema=o["M"].get("has_response_schema", {}).get("BOOL", False),
                )
                for o in item["operations"]["L"]
            ),
            status=RevisionStatus(item["status"]["S"]),
            created_by=item["created_by"]["S"],
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            target_id=_opt(item, "target_id"),
            web_hosts=tuple(h["S"] for h in item.get("web_hosts", {}).get("L", [])),
        )

    def _audit(
        self,
        tenant_id: str,
        action: AuditAction,
        actor: str,
        target: str,
        details: dict[str, DetailValue],
    ) -> "TransactWriteItemTypeDef":
        return audit_put(
            self._table,
            AuditEvent(
                workspace_id=tenant_id,
                action=action,
                actor=actor,
                target=target,
                at=self._clock(),
                details=details,
            ),
        )

    def _transact(self, items: list["TransactWriteItemTypeDef"]) -> None:
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _CANCELLED:
                raise ConnectorChangedError() from None
            raise

    # ------------------------------------------------------------------ reads

    def get(self, tenant_id: str, connector_id: str) -> Connector:
        item = self._client.get_item(
            TableName=self._table, Key=self._key(tenant_id, connector_id), ConsistentRead=True
        ).get("Item")
        if item is None:
            raise ConnectorNotFoundError()
        return self._connector(dict(item))

    def list(self, tenant_id: str) -> list[Connector]:
        resp = self._client.query(
            TableName=self._table,
            KeyConditionExpression="#pk = :pk AND begins_with(#sk, :prefix)",
            ExpressionAttributeNames={"#pk": PK, "#sk": SK},
            ExpressionAttributeValues={
                ":pk": _s(tenant_pk(tenant_id)),
                ":prefix": _s(CONNECTOR_SK_PREFIX),
            },
            ConsistentRead=True,
        )
        found = [self._connector(dict(i)) for i in resp.get("Items", [])]
        return sorted(found, key=lambda c: c.created_at)

    def revision(self, tenant_id: str, connector_id: str, number: int) -> ConnectorRevision:
        item = self._client.get_item(
            TableName=self._table,
            Key=self._rev_key(tenant_id, connector_id, number),
            ConsistentRead=True,
        ).get("Item")
        if item is None:
            raise ConnectorNotFoundError()
        return self._revision(dict(item))

    def schema(self, tenant_id: str, connector_id: str, number: int) -> str:
        item = self._client.get_item(
            TableName=self._table,
            Key=self._rev_key(tenant_id, connector_id, number),
            ConsistentRead=True,
            ProjectionExpression="#schema",
            ExpressionAttributeNames={"#schema": "schema"},
        ).get("Item")
        if item is None:
            raise ConnectorNotFoundError()
        return str(item["schema"]["S"])

    def revisions(self, tenant_id: str, connector_id: str) -> builtins.list[ConnectorRevision]:
        items: builtins.list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(connector_revisions_pk(tenant_id, connector_id)),
                ":prefix": _s(REVISION_SK_PREFIX),
            },
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.query(**params)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                break
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return [self._revision(i) for i in items]

    def pins(self, tenant_id: str, connector_id: str) -> builtins.list[Pin]:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(connector_revisions_pk(tenant_id, connector_id)),
                ":prefix": _s(PIN_SK_PREFIX),
            },
            "ConsistentRead": True,
        }
        found: builtins.list[Pin] = []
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

    # ------------------------------------------------------------------ pinning

    def pin_items(
        self, tenant_id: str, agent_id: str, version: int, pinned: "builtins.list[PinnedTool]"
    ) -> "builtins.list[TransactWriteItemTypeDef]":
        """For `LifecycleRepository.create_version`'s transaction: each pinned revision
        is still its connector's current one, and ready, and the pin is recorded."""
        items: builtins.list[TransactWriteItemTypeDef] = []
        for tool in pinned:
            items.append(
                {
                    "ConditionCheck": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, tool.connector_id),
                        "ConditionExpression": (
                            "current_revision = :rev AND "
                            "(attribute_not_exists(deleting) OR deleting = :false)"
                        ),
                        "ExpressionAttributeValues": {
                            ":rev": _n(tool.revision),
                            ":false": {"BOOL": False},
                        },
                    }
                }
            )
            items.append(
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            PK: _s(connector_revisions_pk(tenant_id, tool.connector_id)),
                            SK: _s(pin_sk(agent_id, version)),
                            "entity": _s("connector_pin"),
                            "agent_id": _s(agent_id),
                            "version": _n(version),
                            "revision": _n(tool.revision),
                        },
                    }
                }
            )
        return items

    # ------------------------------------------------------------------ writes

    def create(
        self, connector: Connector, revision: ConnectorRevision, schema: str, *, actor: str
    ) -> None:
        """The connector, its first revision (creating) and the count, in one write."""
        try:
            self._transact(
                [
                    {
                        "Update": {
                            "TableName": self._table,
                            "Key": self._counter_key(connector.tenant_id),
                            "UpdateExpression": "ADD #count :one SET entity = :entity",
                            "ConditionExpression": (
                                "attribute_not_exists(#count) OR #count < :max"
                            ),
                            "ExpressionAttributeNames": {"#count": "count"},
                            "ExpressionAttributeValues": {
                                ":one": _n(1),
                                ":max": _n(MAX_CONNECTORS_PER_WORKSPACE),
                                ":entity": _s("connector_count"),
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                **self._key(connector.tenant_id, connector.id),
                                **self._connector_item(connector),
                            },
                            "ConditionExpression": "attribute_not_exists(#pk)",
                            "ExpressionAttributeNames": {"#pk": PK},
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                **self._rev_key(connector.tenant_id, connector.id, 1),
                                **self._revision_item(revision, schema),
                            },
                            "ConditionExpression": "attribute_not_exists(#pk)",
                            "ExpressionAttributeNames": {"#pk": PK},
                        }
                    },
                    self._audit(
                        connector.tenant_id,
                        AuditAction.CONNECTOR_CREATED,
                        actor,
                        connector.id,
                        {
                            "name": connector.name,
                            "server": revision.server_url or ",".join(revision.web_hosts),
                            "auth": connector.auth.location.value if connector.auth else "none",
                            "kind": connector.kind.value,
                        },
                    ),
                ]
            )
        except ConnectorChangedError:
            raise ConnectorLimitError() from None

    def add_revision(
        self, connector: Connector, revision: ConnectorRevision, schema: str, *, actor: str
    ) -> None:
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            **self._rev_key(connector.tenant_id, connector.id, revision.number),
                            **self._revision_item(revision, schema),
                        },
                        "ConditionExpression": "attribute_not_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": self._table,
                        "Key": self._key(connector.tenant_id, connector.id),
                        "ConditionExpression": (
                            "attribute_exists(#pk) AND "
                            "(attribute_not_exists(deleting) OR deleting = :false)"
                        ),
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {":false": {"BOOL": False}},
                    }
                },
                self._audit(
                    connector.tenant_id,
                    AuditAction.CONNECTOR_REVISED,
                    actor,
                    connector.id,
                    {
                        "revision": revision.number,
                        "server": revision.server_url or ",".join(revision.web_hosts),
                    },
                ),
            ]
        )

    def revision_ready(
        self, tenant_id: str, connector_id: str, number: int, target_id: str
    ) -> None:
        """The revision's target exists: it becomes the one new versions pin."""
        now = self._clock().isoformat()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._rev_key(tenant_id, connector_id, number),
                        "UpdateExpression": "SET #status = :ready, target_id = :tid",
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#status": "status", "#pk": PK},
                        "ExpressionAttributeValues": {
                            ":ready": _s(RevisionStatus.READY.value),
                            ":tid": _s(target_id),
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, connector_id),
                        "UpdateExpression": "SET current_revision = :n, updated_at = :now",
                        "ConditionExpression": "attribute_exists(#pk) AND current_revision < :n",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {":n": _n(number), ":now": _s(now)},
                    }
                },
            ]
        )

    def revision_failed(self, tenant_id: str, connector_id: str, number: int) -> None:
        self._client.update_item(
            TableName=self._table,
            Key=self._rev_key(tenant_id, connector_id, number),
            UpdateExpression="SET #status = :failed",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":failed": _s(RevisionStatus.FAILED.value)},
        )

    def set_knowledge(
        self, tenant_id: str, connector_id: str, knowledge_base_id: str, data_source_id: str
    ) -> None:
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, connector_id),
                        "UpdateExpression": "SET knowledge_base_id = :kb, data_source_id = :ds",
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {
                            ":kb": _s(knowledge_base_id),
                            ":ds": _s(data_source_id),
                        },
                    }
                }
            ]
        )

    def set_credential(
        self,
        tenant_id: str,
        connector_id: str,
        provider_arn: str,
        secret_arn: str,
        *,
        actor: str,
        rotated: bool,
    ) -> None:
        items: list[TransactWriteItemTypeDef] = [
            {
                "Update": {
                    "TableName": self._table,
                    "Key": self._key(tenant_id, connector_id),
                    "UpdateExpression": (
                        "SET credential_provider_arn = :p, secret_arn = :s, updated_at = :now"
                    ),
                    "ConditionExpression": "attribute_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                    "ExpressionAttributeValues": {
                        ":p": _s(provider_arn),
                        ":s": _s(secret_arn),
                        ":now": _s(self._clock().isoformat()),
                    },
                }
            }
        ]
        if rotated:
            items.append(
                self._audit(tenant_id, AuditAction.CONNECTOR_KEY_CHANGED, actor, connector_id, {})
            )
        self._transact(items)

    def set_blocked(
        self,
        tenant_id: str,
        connector_id: str,
        *,
        blocked_all: bool,
        operations: "builtins.list[str]",
        actor: str,
    ) -> None:
        """Record the kill switch (the Cedar policy is written first), with its audit."""
        blocked = blocked_all or bool(operations)
        values: dict[str, AttributeValueTypeDef] = {
            ":all": {"BOOL": blocked_all},
            ":now": _s(self._clock().isoformat()),
        }
        update = "SET blocked_all = :all, updated_at = :now"
        if operations:
            update += ", blocked_operations = :ops"
            values[":ops"] = {"SS": sorted(set(operations))}
        else:
            update += " REMOVE blocked_operations"
        details: dict[str, DetailValue] = {
            "all": blocked_all,
            "operations": ",".join(sorted(operations)),
        }
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, connector_id),
                        "UpdateExpression": update,
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": values,
                    }
                },
                self._audit(
                    tenant_id,
                    AuditAction.CONNECTOR_BLOCKED if blocked else AuditAction.CONNECTOR_UNBLOCKED,
                    actor,
                    connector_id,
                    details if blocked else {},
                ),
            ]
        )

    def mark_deleting(self, connector: Connector, *, actor: str) -> None:
        """Deletion starts: no version can pin the connector from now on. The AWS
        resources and the records are removed next; a repeated DELETE finishes the job
        if this one stops halfway."""
        if connector.deleting:
            return
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(connector.tenant_id, connector.id),
                        "UpdateExpression": "SET deleting = :true, updated_at = :now",
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {
                            ":true": {"BOOL": True},
                            ":now": _s(self._clock().isoformat()),
                        },
                    }
                },
                self._audit(
                    connector.tenant_id,
                    AuditAction.CONNECTOR_DELETED,
                    actor,
                    connector.id,
                    {"name": connector.name},
                ),
            ]
        )

    def remove(self, connector: Connector) -> None:
        """The last step of a deletion: the connector record and its count."""
        self._transact(
            [
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._key(connector.tenant_id, connector.id),
                        "ConditionExpression": "deleting = :true",
                        "ExpressionAttributeValues": {":true": {"BOOL": True}},
                    }
                },
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._counter_key(connector.tenant_id),
                        "UpdateExpression": "ADD #count :minus",
                        "ConditionExpression": "#count > :zero",
                        "ExpressionAttributeNames": {"#count": "count"},
                        "ExpressionAttributeValues": {":minus": _n(-1), ":zero": _n(0)},
                    }
                },
            ]
        )

    def delete_revision(self, tenant_id: str, connector_id: str, number: int) -> None:
        self._client.delete_item(
            TableName=self._table, Key=self._rev_key(tenant_id, connector_id, number)
        )

    def delete_pin(self, tenant_id: str, connector_id: str, agent_id: str, version: int) -> None:
        self._client.delete_item(
            TableName=self._table,
            Key={
                PK: _s(connector_revisions_pk(tenant_id, connector_id)),
                SK: _s(pin_sk(agent_id, version)),
            },
        )
