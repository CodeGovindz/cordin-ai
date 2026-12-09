"""Tenant-scoped storage for agent drafts.

Every method takes `tenant_id` and builds keys from it; callers can never pass a raw key.
Updates use optimistic concurrency: a write succeeds only if the stored revision equals
the revision the caller last read.
"""

import base64
import binascii
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from cordin.core.errors import AppError, NotFoundError, PreconditionFailedError
from cordin.domain.agents import SPEC_SCHEMA_VERSION, Agent, AgentSpec, is_agent_id, new_agent_id
from cordin.repositories.table import AGENT_SK_PREFIX, PK, SK, agent_sk, tenant_pk

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef

_serializer: Final = TypeSerializer()
_deserializer: Final = TypeDeserializer()

ENTITY: Final = "agent"


class AgentNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Agent not found.")


class RevisionMismatchError(PreconditionFailedError):
    def __init__(self, current_revision: int) -> None:
        super().__init__(
            "The agent was changed by another request. Fetch it again and retry with the new ETag."
        )
        self.current_revision = current_revision


class InvalidCursorError(AppError):
    code = "invalid_cursor"

    def __init__(self) -> None:
        super().__init__("The pagination cursor is invalid.")


@dataclass(frozen=True, slots=True)
class AgentPage:
    items: list[Agent]
    next_cursor: str | None


def _now() -> datetime:
    return datetime.now(UTC)


def _to_attr(value: Any) -> "AttributeValueTypeDef":
    # DynamoDB has no float type; round-trip through JSON so floats become Decimals.
    normalised = json.loads(json.dumps(value), parse_float=Decimal)
    return _serializer.serialize(normalised)


def _from_attr(value: "AttributeValueTypeDef") -> Any:
    return _deserializer.deserialize(value)


def _encode_cursor(agent_id: str) -> str:
    raw = json.dumps({"a": agent_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> str:
    """Return the agent ID inside a cursor. The tenant part of the key is never taken
    from the client, so a forged cursor cannot move a query into another partition."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise InvalidCursorError from exc
    agent_id = data.get("a") if isinstance(data, dict) else None
    if not isinstance(agent_id, str) or not is_agent_id(agent_id):
        raise InvalidCursorError
    return agent_id


class AgentRepository:
    def __init__(
        self,
        client: "DynamoDBClient",
        table_name: str,
        *,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        # Timestamps come from the clock so tests control them. Wall-clock time can repeat
        # between two writes (Windows ticks every 15.6 ms on Python 3.12); ordering
        # between versions is the revision number, not updated_at.
        self._clock = clock
        self._client = client
        self._table = table_name

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _key(tenant_id: str, agent_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: {"S": tenant_pk(tenant_id)}, SK: {"S": agent_sk(agent_id)}}

    @staticmethod
    def _to_item(agent: Agent) -> dict[str, "AttributeValueTypeDef"]:
        return {
            **AgentRepository._key(agent.tenant_id, agent.id),
            "entity": {"S": ENTITY},
            "agent_id": {"S": agent.id},
            "tenant_id": {"S": agent.tenant_id},
            "schema_version": {"N": str(SPEC_SCHEMA_VERSION)},
            "spec": _to_attr(agent.spec.model_dump(mode="json")),
            "revision": {"N": str(agent.revision)},
            "created_at": {"S": agent.created_at.isoformat()},
            "updated_at": {"S": agent.updated_at.isoformat()},
        }

    @staticmethod
    def _from_item(item: dict[str, "AttributeValueTypeDef"]) -> Agent:
        return Agent(
            id=str(_from_attr(item["agent_id"])),
            tenant_id=str(_from_attr(item["tenant_id"])),
            spec=AgentSpec.model_validate(_from_attr(item["spec"])),
            revision=int(_from_attr(item["revision"])),
            created_at=datetime.fromisoformat(str(_from_attr(item["created_at"]))),
            updated_at=datetime.fromisoformat(str(_from_attr(item["updated_at"]))),
        )

    # ------------------------------------------------------------------ operations

    def create(self, tenant_id: str, spec: AgentSpec) -> Agent:
        now = self._clock()
        agent = Agent(
            id=new_agent_id(),
            tenant_id=tenant_id,
            spec=spec,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        # The ID is random (128 bits); the condition turns a collision into an error
        # instead of a silent overwrite.
        self._client.put_item(
            TableName=self._table,
            Item=self._to_item(agent),
            ConditionExpression="attribute_not_exists(PK)",
        )
        return agent

    def get(self, tenant_id: str, agent_id: str) -> Agent:
        resp = self._client.get_item(
            TableName=self._table, Key=self._key(tenant_id, agent_id), ConsistentRead=True
        )
        item = resp.get("Item")
        if item is None:
            raise AgentNotFoundError
        return self._from_item(item)

    def list(self, tenant_id: str, *, limit: int, cursor: str | None = None) -> AgentPage:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
            "ExpressionAttributeValues": {
                ":pk": {"S": tenant_pk(tenant_id)},
                ":prefix": {"S": AGENT_SK_PREFIX},
            },
            "Limit": limit,
        }
        if cursor is not None:
            params["ExclusiveStartKey"] = self._key(tenant_id, _decode_cursor(cursor))
        resp = self._client.query(**params)
        items = [self._from_item(i) for i in resp.get("Items", [])]
        last = resp.get("LastEvaluatedKey")
        next_cursor = None
        if last is not None:
            next_cursor = _encode_cursor(str(_from_attr(last[SK])).removeprefix(AGENT_SK_PREFIX))
        return AgentPage(items=items, next_cursor=next_cursor)

    def replace(
        self, tenant_id: str, agent_id: str, spec: AgentSpec, *, expected_revision: int
    ) -> Agent:
        now = self._clock()
        try:
            resp = self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, agent_id),
                UpdateExpression=(
                    "SET #spec = :spec, #rev = #rev + :one, updated_at = :now, "
                    "schema_version = :schema"
                ),
                ConditionExpression="attribute_exists(PK) AND #rev = :expected",
                ExpressionAttributeNames={"#spec": "spec", "#rev": "revision"},
                ExpressionAttributeValues={
                    ":spec": _to_attr(spec.model_dump(mode="json")),
                    ":one": {"N": "1"},
                    ":now": {"S": now.isoformat()},
                    ":schema": {"N": str(SPEC_SCHEMA_VERSION)},
                    ":expected": {"N": str(expected_revision)},
                },
                ReturnValues="ALL_NEW",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            self._raise_condition_failure(exc)
            raise
        return self._from_item(resp["Attributes"])

    def delete(self, tenant_id: str, agent_id: str) -> None:
        try:
            self._client.delete_item(
                TableName=self._table,
                Key=self._key(tenant_id, agent_id),
                ConditionExpression="attribute_exists(PK)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise AgentNotFoundError from exc
            raise

    @staticmethod
    def _raise_condition_failure(exc: ClientError) -> None:
        """Tell "no such agent" apart from "agent changed", using the item DynamoDB
        returns with a failed condition. Other errors are left for the caller."""
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            return
        old: Any = exc.response.get("Item")
        if not old:
            raise AgentNotFoundError from exc
        raise RevisionMismatchError(int(_from_attr(old["revision"]))) from exc
