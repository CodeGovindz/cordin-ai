"""API keys (Task 7b). Each key is stored twice, in one transaction with its audit entry:

- `APIKEY#<key_id>` / `APIKEY`: the authoritative record, with the secret's hash. A
  request is authenticated by reading it with the ID from the key itself.
- `TENANT#<ws>` / `APIKEY#<key_id>`: the workspace's listing copy, without the hash.

Both expire by TTL 30 days after the key does, so expired keys still show in the list
for a while.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError, UnauthenticatedError
from cordin.domain.api_keys import (
    MAX_KEYS_PER_WORKSPACE,
    ApiKey,
    new_key,
    parse_key,
    secret_matches,
)
from cordin.domain.audit import AuditAction, AuditEvent
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    APIKEY_SK,
    APIKEY_SK_PREFIX,
    PK,
    SK,
    TTL_ATTRIBUTE,
    apikey_listing_sk,
    apikey_pk,
    tenant_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

logger = logging.getLogger("cordin.repositories.api_keys")

_LISTING_GRACE: Final = timedelta(days=30)


class InvalidApiKeyError(UnauthenticatedError):
    code = "invalid_api_key"

    def __init__(self) -> None:
        # One message for every reason, so a caller cannot probe which keys exist.
        super().__init__("The API key is not valid.")


class ApiKeyNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("API key not found.")


class TooManyApiKeysError(ConflictError):
    code = "limit_reached"

    def __init__(self) -> None:
        super().__init__(f"A workspace can have at most {MAX_KEYS_PER_WORKSPACE} active keys.")


class ApiKeyConcurrentChangeError(ConflictError):
    def __init__(self) -> None:
        super().__init__("The key changed while you were revoking it. Reload and try again.")


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


class ApiKeyRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    # ------------------------------------------------------------------ keys

    @staticmethod
    def _main_key(key_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(apikey_pk(key_id)), SK: _s(APIKEY_SK)}

    @staticmethod
    def _listing_key(tenant_id: str, key_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(tenant_pk(tenant_id)), SK: _s(apikey_listing_sk(key_id))}

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _attrs(key: ApiKey) -> dict[str, "AttributeValueTypeDef"]:
        attrs: dict[str, AttributeValueTypeDef] = {
            "entity": _s("api_key"),
            "key_id": _s(key.id),
            "tenant_id": _s(key.tenant_id),
            "name": _s(key.name),
            "agent_ids": {"SS": sorted(key.agent_ids)},
            "created_by": _s(key.created_by),
            "created_at": _s(key.created_at.isoformat()),
            "expires_at": _s(key.expires_at.isoformat()),
            TTL_ATTRIBUTE: {"N": str(int((key.expires_at + _LISTING_GRACE).timestamp()))},
        }
        return attrs

    @staticmethod
    def _from_item(item: dict[str, Any]) -> ApiKey:
        return ApiKey(
            id=item["key_id"]["S"],
            tenant_id=item["tenant_id"]["S"],
            name=item["name"]["S"],
            agent_ids=frozenset(item["agent_ids"]["SS"]),
            created_by=item["created_by"]["S"],
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            expires_at=datetime.fromisoformat(item["expires_at"]["S"]),
            revoked_at=(
                datetime.fromisoformat(item["revoked_at"]["S"]) if "revoked_at" in item else None
            ),
            revoked_by=item["revoked_by"]["S"] if "revoked_by" in item else None,
        )

    # ------------------------------------------------------------------ operations

    def create(
        self,
        tenant_id: str,
        *,
        name: str,
        agent_ids: frozenset[str],
        lifetime: timedelta,
        actor: str,
    ) -> tuple[ApiKey, str]:
        """Returns the key and its full secret form, which is never stored or shown again."""
        now = self._clock()
        if len([k for k in self.list(tenant_id) if k.usable_at(now)]) >= MAX_KEYS_PER_WORKSPACE:
            raise TooManyApiKeysError()
        key_id, full_key, stored_hash = new_key()
        key = ApiKey(
            id=key_id,
            tenant_id=tenant_id,
            name=name,
            agent_ids=agent_ids,
            created_by=actor,
            created_at=now,
            expires_at=now + lifetime,
        )
        attrs = self._attrs(key)
        items: list[TransactWriteItemTypeDef] = [
            {
                "Put": {
                    "TableName": self._table,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            }
            for item in (
                {**self._main_key(key_id), **attrs, "secret_sha256": _s(stored_hash)},
                {**self._listing_key(tenant_id, key_id), **attrs},
            )
        ]
        items.append(
            audit_put(
                self._table,
                AuditEvent(
                    workspace_id=tenant_id,
                    action=AuditAction.APIKEY_CREATED,
                    actor=actor,
                    target=key_id,
                    at=now,
                    details={
                        "name": name,
                        "agents": ",".join(sorted(agent_ids)),
                        "expires_at": key.expires_at.isoformat(),
                    },
                ),
            )
        )
        self._client.transact_write_items(TransactItems=items)
        return key, full_key

    def list(self, tenant_id: str) -> list[ApiKey]:
        """Newest first."""
        resp = self._client.query(
            TableName=self._table,
            KeyConditionExpression="#pk = :pk AND begins_with(#sk, :prefix)",
            ExpressionAttributeNames={"#pk": PK, "#sk": SK},
            ExpressionAttributeValues={
                ":pk": _s(tenant_pk(tenant_id)),
                ":prefix": _s(APIKEY_SK_PREFIX),
            },
            ConsistentRead=True,
        )
        keys = [self._from_item(i) for i in resp.get("Items", [])]
        return sorted(keys, key=lambda k: k.created_at, reverse=True)

    def revoke(self, tenant_id: str, key_id: str, *, actor: str) -> None:
        item = self._client.get_item(
            TableName=self._table, Key=self._listing_key(tenant_id, key_id), ConsistentRead=True
        ).get("Item")
        if item is None:
            raise ApiKeyNotFoundError()
        key = self._from_item(dict(item))
        if key.revoked_at is not None:
            return
        now = self._clock()
        values: dict[str, AttributeValueTypeDef] = {
            ":now": _s(now.isoformat()),
            ":actor": _s(actor),
            ":tenant": _s(tenant_id),
        }
        updates: list[TransactWriteItemTypeDef] = [
            {
                "Update": {
                    "TableName": self._table,
                    "Key": key_of,
                    "UpdateExpression": "SET revoked_at = :now, revoked_by = :actor",
                    # The tenant condition makes sure the key belongs to this workspace.
                    "ConditionExpression": (
                        "tenant_id = :tenant AND attribute_not_exists(revoked_at)"
                    ),
                    "ExpressionAttributeValues": values,
                }
            }
            for key_of in (self._main_key(key_id), self._listing_key(tenant_id, key_id))
        ]
        try:
            self._client.transact_write_items(
                TransactItems=[
                    *updates,
                    audit_put(
                        self._table,
                        AuditEvent(
                            workspace_id=tenant_id,
                            action=AuditAction.APIKEY_REVOKED,
                            actor=actor,
                            target=key_id,
                            at=now,
                            details={"name": key.name},
                        ),
                    ),
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                raise ApiKeyConcurrentChangeError() from None
            raise

    def authenticate(self, presented: str) -> ApiKey:
        """The key for a presented `ck_<id>.<secret>`, or InvalidApiKeyError."""
        parsed = parse_key(presented)
        if parsed is None:
            raise InvalidApiKeyError()
        key_id, secret = parsed
        item = self._client.get_item(
            TableName=self._table, Key=self._main_key(key_id), ConsistentRead=True
        ).get("Item")
        if item is None or not secret_matches(secret, item["secret_sha256"]["S"]):
            raise InvalidApiKeyError()
        key = self._from_item(dict(item))
        if not key.usable_at(self._clock()):
            logger.info("revoked or expired API key used", extra={"key_id": key_id})
            raise InvalidApiKeyError()
        return key
