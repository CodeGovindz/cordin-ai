"""Records of the documents in knowledge connectors, and each workspace's stored bytes
(Task 12). Key layout in `table.py`.

- `TENANT#<ws>#CONNECTOR#<id>` / `DOC#<name>`: one uploaded file.
- `TENANT#<ws>` / `KNOWLEDGE`: bytes stored by the workspace, so the cap holds under
  concurrent uploads.
The connector item counts its documents. Every change writes its audit entry in the same
transaction.
"""

import builtins
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError
from cordin.domain.audit import AuditAction, AuditEvent
from cordin.domain.knowledge import MAX_DOCUMENTS, MAX_WORKSPACE_BYTES, Document
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    DOCUMENT_SK_PREFIX,
    KNOWLEDGE_BYTES_SK,
    PK,
    SK,
    connector_revisions_pk,
    connector_sk,
    document_sk,
    tenant_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

_CANCELLED: Final = ("TransactionCanceledException", "ConditionalCheckFailedException")


class StorageLimitError(ConflictError):
    code = "storage_limit_reached"

    def __init__(self) -> None:
        super().__init__(
            f"A workspace can store {MAX_WORKSPACE_BYTES // (1024 * 1024)} MB of documents, "
            f"and a knowledge connector {MAX_DOCUMENTS} of them. Delete some first."
        )


class DocumentChangedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("The documents changed meanwhile. Reload and try again.")


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


class DocumentRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    @staticmethod
    def _key(tenant_id: str, connector_id: str, name: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(connector_revisions_pk(tenant_id, connector_id)), SK: _s(document_sk(name))}

    @staticmethod
    def _document(item: dict[str, Any]) -> Document:
        return Document(
            name=item["name"]["S"],
            size=int(item["size"]["N"]),
            uploaded_by=item["uploaded_by"]["S"],
            uploaded_at=datetime.fromisoformat(item["uploaded_at"]["S"]),
        )

    def get(self, tenant_id: str, connector_id: str, name: str) -> Document | None:
        item = self._client.get_item(
            TableName=self._table,
            Key=self._key(tenant_id, connector_id, name),
            ConsistentRead=True,
        ).get("Item")
        return self._document(dict(item)) if item else None

    def list(self, tenant_id: str, connector_id: str) -> list[Document]:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(connector_revisions_pk(tenant_id, connector_id)),
                ":prefix": _s(DOCUMENT_SK_PREFIX),
            },
            "ConsistentRead": True,
        }
        found: list[Document] = []
        while True:
            resp = self._client.query(**params)
            found += [self._document(dict(i)) for i in resp.get("Items", [])]
            if "LastEvaluatedKey" not in resp:
                return found
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def stored_bytes(self, tenant_id: str) -> int:
        item = self._client.get_item(
            TableName=self._table,
            Key={PK: _s(tenant_pk(tenant_id)), SK: _s(KNOWLEDGE_BYTES_SK)},
            ConsistentRead=True,
        ).get("Item")
        return int(item["bytes"]["N"]) if item else 0

    def put(
        self,
        tenant_id: str,
        connector_id: str,
        document: Document,
        previous: Document | None,
        *,
        actor: str,
    ) -> None:
        """Record an upload, new or replacing `previous`, within both limits."""
        delta = document.size - (previous.size if previous else 0)
        item = {
            **self._key(tenant_id, connector_id, document.name),
            "entity": _s("document"),
            "name": _s(document.name),
            "size": _n(document.size),
            "uploaded_by": _s(document.uploaded_by),
            "uploaded_at": _s(document.uploaded_at.isoformat()),
        }
        put: Any = {"TableName": self._table, "Item": item}
        if previous is None:
            put["ConditionExpression"] = "attribute_not_exists(#pk)"
            put["ExpressionAttributeNames"] = {"#pk": PK}
        else:
            put["ConditionExpression"] = "#size = :old"
            put["ExpressionAttributeNames"] = {"#size": "size"}
            put["ExpressionAttributeValues"] = {":old": _n(previous.size)}
        connector: Any = {
            "TableName": self._table,
            "Key": {PK: _s(tenant_pk(tenant_id)), SK: _s(connector_sk(connector_id))},
            "ConditionExpression": "attribute_exists(#pk) AND "
            "(attribute_not_exists(deleting) OR deleting = :false)",
            "ExpressionAttributeNames": {"#pk": PK},
            "ExpressionAttributeValues": {":false": {"BOOL": False}},
        }
        if previous is None:
            connector["UpdateExpression"] = "ADD documents :one"
            connector["ConditionExpression"] += (
                " AND (attribute_not_exists(documents) OR documents < :max)"
            )
            connector["ExpressionAttributeValues"] |= {":one": _n(1), ":max": _n(MAX_DOCUMENTS)}
        self._write(
            [
                {"Put": put},
                {"Update": connector} if previous is None else {"ConditionCheck": connector},
                self._bytes_update(tenant_id, delta),
                self._audit(
                    tenant_id, AuditAction.DOCUMENT_UPLOADED, actor, connector_id, document
                ),
            ],
            over_limit=StorageLimitError(),
        )

    def remove(self, tenant_id: str, connector_id: str, document: Document, *, actor: str) -> None:
        self._write(
            [
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, connector_id, document.name),
                        "ConditionExpression": "#size = :size",
                        "ExpressionAttributeNames": {"#size": "size"},
                        "ExpressionAttributeValues": {":size": _n(document.size)},
                    }
                },
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": {
                            PK: _s(tenant_pk(tenant_id)),
                            SK: _s(connector_sk(connector_id)),
                        },
                        "UpdateExpression": "ADD documents :minus",
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {":minus": _n(-1)},
                    }
                },
                self._bytes_update(tenant_id, -document.size),
                self._audit(tenant_id, AuditAction.DOCUMENT_DELETED, actor, connector_id, document),
            ],
            over_limit=DocumentChangedError(),
        )

    def _bytes_update(self, tenant_id: str, delta: int) -> "TransactWriteItemTypeDef":
        update: Any = {
            "TableName": self._table,
            "Key": {PK: _s(tenant_pk(tenant_id)), SK: _s(KNOWLEDGE_BYTES_SK)},
            "UpdateExpression": "ADD #bytes :delta SET entity = :entity",
            "ExpressionAttributeNames": {"#bytes": "bytes"},
            "ExpressionAttributeValues": {
                ":delta": _n(delta),
                ":entity": _s("knowledge_bytes"),
            },
        }
        if delta > 0:
            update["ConditionExpression"] = "attribute_not_exists(#bytes) OR #bytes <= :room"
            update["ExpressionAttributeValues"][":room"] = _n(MAX_WORKSPACE_BYTES - delta)
        return {"Update": update}

    def _audit(
        self,
        tenant_id: str,
        action: AuditAction,
        actor: str,
        connector_id: str,
        document: Document,
    ) -> "TransactWriteItemTypeDef":
        return audit_put(
            self._table,
            AuditEvent(
                workspace_id=tenant_id,
                action=action,
                actor=actor,
                target=connector_id,
                at=self._clock(),
                details={"name": document.name, "bytes": document.size},
            ),
        )

    def _write(
        self, items: builtins.list["TransactWriteItemTypeDef"], *, over_limit: ConflictError
    ) -> None:
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in _CANCELLED:
                raise
            reasons = [r.get("Code") for r in exc.response.get("CancellationReasons", [])]
            # The count (on the connector) and the bytes are the second and third items.
            if "ConditionalCheckFailed" in reasons[1:3]:
                raise over_limit from None
            raise DocumentChangedError() from None
