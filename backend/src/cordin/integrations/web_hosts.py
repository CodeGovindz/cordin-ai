"""Which hosts each web connector target may fetch (Task 11b, ADR-0012).

The fetch Lambda is told the target and tool it was called as, never the caller, so the
hosts belong to the target. They live in `cordin-<stage>-web-hosts` in AWS (where the
Lambda runs), keyed by the target's never-reused name, written before the target exists,
never changed, and removed after the target is deleted.
"""

from typing import TYPE_CHECKING, Any, Protocol

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient


class WebHostsStore(Protocol):
    def put(self, target_name: str, hosts: tuple[str, ...]) -> None:
        """Store the target's hosts; storing the same hosts again is fine."""
        ...

    def get(self, target_name: str) -> tuple[str, ...] | None: ...

    def delete(self, target_name: str) -> None: ...


class DynamoWebHosts:
    def __init__(self, client: "DynamoDBClient", table: str) -> None:
        self._client, self._table = client, table

    def put(self, target_name: str, hosts: tuple[str, ...]) -> None:
        try:
            self._client.put_item(
                TableName=self._table,
                Item={"pk": {"S": target_name}, "hosts": {"L": [{"S": h} for h in hosts]}},
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            if self.get(target_name) != hosts:  # a target's hosts never change
                raise

    def get(self, target_name: str) -> tuple[str, ...] | None:
        item: dict[str, Any] = self._client.get_item(
            TableName=self._table, Key={"pk": {"S": target_name}}, ConsistentRead=True
        ).get("Item", {})
        if "hosts" not in item:
            return None
        return tuple(h["S"] for h in item["hosts"]["L"])

    def delete(self, target_name: str) -> None:
        self._client.delete_item(TableName=self._table, Key={"pk": {"S": target_name}})
