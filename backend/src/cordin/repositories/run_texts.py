"""Storage for the text of runs (ADR-0018).

PK = TENANT#<ws>#RUNTEXT#<agent_id>, SK = RUN#<run_id>. One partition per agent, so that
deleting an agent or a conversation finds its rows without a scan.
"""

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Any

from cordin.domain.history import RUN_TEXT_RETENTION, RunText
from cordin.repositories.table import PK, SK, TTL_ATTRIBUTE, run_sk, run_text_pk

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient


class RunTextRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    def put(
        self, tenant_id: str, agent_id: str, run_id: str, text: RunText, *, started: datetime
    ) -> None:
        item: dict[str, Any] = {
            PK: {"S": run_text_pk(tenant_id, agent_id)},
            SK: {"S": run_sk(run_id)},
            "entity": {"S": "run_text"},
            "text": {"S": text.model_dump_json()},
            TTL_ATTRIBUTE: {"N": str(int((started + RUN_TEXT_RETENTION).timestamp()))},
        }
        if text.conversation_id is not None:
            item["conversation_id"] = {"S": text.conversation_id}
        self._client.put_item(TableName=self._table, Item=item)

    def get(self, tenant_id: str, agent_id: str, run_id: str) -> tuple[RunText, int] | None:
        """The text and when it goes (epoch seconds). DynamoDB deletes late, so expiry is
        checked here."""
        item = self._client.get_item(
            TableName=self._table,
            Key={PK: {"S": run_text_pk(tenant_id, agent_id)}, SK: {"S": run_sk(run_id)}},
            ConsistentRead=True,
        ).get("Item")
        if item is None:
            return None
        until = int(item[TTL_ATTRIBUTE]["N"])
        if until <= self._clock().timestamp():
            return None
        return RunText.model_validate_json(item["text"]["S"]), until

    def delete_agent(self, tenant_id: str, agent_id: str) -> None:
        for key in list(self._keys(tenant_id, agent_id)):
            self._client.delete_item(TableName=self._table, Key=key)

    def delete_conversation(self, tenant_id: str, agent_id: str, conversation_id: str) -> None:
        for key in list(self._keys(tenant_id, agent_id, conversation_id=conversation_id)):
            self._client.delete_item(TableName=self._table, Key=key)

    def _keys(
        self, tenant_id: str, agent_id: str, *, conversation_id: str | None = None
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {":pk": {"S": run_text_pk(tenant_id, agent_id)}},
            "ProjectionExpression": "#pk, #sk",
            "ConsistentRead": True,
        }
        if conversation_id is not None:
            params["FilterExpression"] = "conversation_id = :conversation"
            params["ExpressionAttributeValues"][":conversation"] = {"S": conversation_id}
        while True:
            response = self._client.query(**params)
            yield from response.get("Items", [])
            if "LastEvaluatedKey" not in response:
                return
            params["ExclusiveStartKey"] = response["LastEvaluatedKey"]
