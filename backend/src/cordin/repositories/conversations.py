"""Conversations (Task 13). Key layout in `table.py`.

- `TENANT#<ws>#CHATS#<principal>` / `CHAT#<id>`: one conversation. The principal is part
  of the key, so nobody can reach another's.
- `TENANT#<ws>#CHAT#<id>` / `TRANSCRIPT`: its exchanges.
Both expire 30 days after the last message; reads check expiry themselves. One run at a
time writes to a conversation: it holds a lease on the first item.
"""

import builtins
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.conversations import (
    RETENTION,
    Conversation,
    Exchange,
    new_conversation_id,
    stored_exchanges,
    title_of,
)
from cordin.repositories.table import (
    CHAT_SK_PREFIX,
    PK,
    SK,
    TRANSCRIPT_SK,
    TTL_ATTRIBUTE,
    chat_pk,
    chat_sk,
    chats_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef

_CANCELLED: Final = ("TransactionCanceledException", "ConditionalCheckFailedException")
MAX_LISTED: Final = 100


class ConversationNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Conversation not found.")


class ConversationBusyError(ConflictError):
    code = "conversation_busy"

    def __init__(self) -> None:
        super().__init__("This conversation is still answering an earlier message.")


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


class ConversationRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    @staticmethod
    def _key(tenant_id: str, principal: str, conversation_id: str) -> Any:
        return {PK: _s(chats_pk(tenant_id, principal)), SK: _s(chat_sk(conversation_id))}

    @staticmethod
    def _transcript_key(tenant_id: str, conversation_id: str) -> Any:
        return {PK: _s(chat_pk(tenant_id, conversation_id)), SK: _s(TRANSCRIPT_SK)}

    def _now(self) -> int:
        return int(self._clock().timestamp())

    def _expired(self, item: dict[str, Any]) -> bool:
        return int(item[TTL_ATTRIBUTE]["N"]) <= self._now()

    @staticmethod
    def _conversation(item: dict[str, Any]) -> Conversation:
        return Conversation(
            id=item["conversation_id"]["S"],
            tenant_id=item["tenant_id"]["S"],
            agent_id=item["agent_id"]["S"],
            principal=item["principal"]["S"],
            title=item.get("title", {}).get("S", ""),
            exchanges=int(item["exchanges"]["N"]),
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            updated_at=datetime.fromisoformat(item["updated_at"]["S"]),
        )

    def create(self, tenant_id: str, principal: str, agent_id: str) -> Conversation:
        now = self._clock()
        conversation = Conversation(
            id=new_conversation_id(),
            tenant_id=tenant_id,
            agent_id=agent_id,
            principal=principal,
            title="",
            exchanges=0,
            created_at=now,
            updated_at=now,
        )
        self._client.put_item(
            TableName=self._table,
            Item={
                **self._key(tenant_id, principal, conversation.id),
                "entity": _s("conversation"),
                "conversation_id": _s(conversation.id),
                "tenant_id": _s(tenant_id),
                "agent_id": _s(agent_id),
                "principal": _s(principal),
                "exchanges": _n(0),
                "created_at": _s(now.isoformat()),
                "updated_at": _s(now.isoformat()),
                TTL_ATTRIBUTE: _n(int((now + RETENTION).timestamp())),
            },
            ConditionExpression="attribute_not_exists(#pk)",
            ExpressionAttributeNames={"#pk": PK},
        )
        return conversation

    def get(
        self, tenant_id: str, principal: str, agent_id: str, conversation_id: str
    ) -> Conversation:
        item = self._client.get_item(
            TableName=self._table,
            Key=self._key(tenant_id, principal, conversation_id),
            ConsistentRead=True,
        ).get("Item")
        if item is None or self._expired(dict(item)):
            raise ConversationNotFoundError()
        found = self._conversation(dict(item))
        if found.agent_id != agent_id:
            raise ConversationNotFoundError()
        return found

    def list(self, tenant_id: str, principal: str, agent_id: str) -> list[Conversation]:
        """The principal's conversations with the agent, newest first."""
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(chats_pk(tenant_id, principal)),
                ":prefix": _s(CHAT_SK_PREFIX),
            },
            "ConsistentRead": True,
        }
        found: list[Conversation] = []
        while True:
            resp = self._client.query(**params)
            found += [
                self._conversation(dict(i))
                for i in resp.get("Items", [])
                if i["agent_id"]["S"] == agent_id and not self._expired(dict(i))
            ]
            if "LastEvaluatedKey" not in resp:
                break
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return sorted(found, key=lambda c: c.updated_at, reverse=True)[:MAX_LISTED]

    def transcript(self, tenant_id: str, conversation_id: str) -> builtins.list[Exchange]:
        """Call only after `get` has shown the caller owns the conversation."""
        item = self._client.get_item(
            TableName=self._table,
            Key=self._transcript_key(tenant_id, conversation_id),
            ConsistentRead=True,
        ).get("Item")
        if item is None:
            return []
        return [
            Exchange(
                user=e["M"]["u"]["S"],
                assistant=e["M"]["a"]["S"],
                at=datetime.fromisoformat(e["M"]["at"]["S"]),
            )
            for e in item["exchanges"]["L"]
        ]

    def lock(
        self, tenant_id: str, principal: str, conversation_id: str, run_id: str, until: datetime
    ) -> None:
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, principal, conversation_id),
                UpdateExpression="SET busy_run = :run, busy_until = :until",
                ConditionExpression=(
                    "attribute_exists(#pk) AND "
                    "(attribute_not_exists(busy_until) OR busy_until < :now)"
                ),
                ExpressionAttributeNames={"#pk": PK},
                ExpressionAttributeValues={
                    ":run": _s(run_id),
                    ":until": _n(int(until.timestamp())),
                    ":now": _n(self._now()),
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in _CANCELLED:
                raise
            raise ConversationBusyError() from None

    def unlock(self, tenant_id: str, principal: str, conversation_id: str, run_id: str) -> None:
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, principal, conversation_id),
                UpdateExpression="REMOVE busy_run, busy_until",
                ConditionExpression="busy_run = :run",
                ExpressionAttributeValues={":run": _s(run_id)},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in _CANCELLED:
                raise

    def append(
        self,
        tenant_id: str,
        principal: str,
        conversation_id: str,
        run_id: str,
        exchange: Exchange,
    ) -> bool:
        """Add the exchange and release the lease. False if the conversation was deleted
        meanwhile, or the lease was lost: then nothing is written."""
        kept = stored_exchanges([*self.transcript(tenant_id, conversation_id), exchange])
        expires = _n(int((exchange.at + RETENTION).timestamp()))
        try:
            self._client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self._table,
                            "Key": self._key(tenant_id, principal, conversation_id),
                            "UpdateExpression": (
                                "SET updated_at = :at, #ttl = :ttl, exchanges = :count, "
                                "title = if_not_exists(title, :title) "
                                "REMOVE busy_run, busy_until"
                            ),
                            "ConditionExpression": "busy_run = :run",
                            "ExpressionAttributeNames": {"#ttl": TTL_ATTRIBUTE},
                            "ExpressionAttributeValues": {
                                ":at": _s(exchange.at.isoformat()),
                                ":ttl": expires,
                                ":count": _n(len(kept)),
                                ":run": _s(run_id),
                                ":title": _s(title_of(exchange.user)),
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                **self._transcript_key(tenant_id, conversation_id),
                                "entity": _s("transcript"),
                                "exchanges": {
                                    "L": [
                                        {
                                            "M": {
                                                "u": _s(e.user),
                                                "a": _s(e.assistant),
                                                "at": _s(e.at.isoformat()),
                                            }
                                        }
                                        for e in kept
                                    ]
                                },
                                TTL_ATTRIBUTE: expires,
                            },
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in _CANCELLED:
                raise
            return False
        return True

    def delete(self, tenant_id: str, principal: str, conversation_id: str) -> None:
        self._client.transact_write_items(
            TransactItems=[
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, principal, conversation_id),
                    }
                },
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._transcript_key(tenant_id, conversation_id),
                    }
                },
            ]
        )
