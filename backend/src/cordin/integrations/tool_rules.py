"""Built-in tool rules for the `before_tool_call` hook (Task 11, ADR-0011).

Rules live in `cordin-<stage>-tool-rules` in AWS, because the hook runs there. Each item
is keyed by the rules' own name (`cordin_<sha256>`), written once and never changed:
equal rules share an item, and a harness version always finds the rules it was built
with. Nothing ever deletes an item; they are a few hundred bytes each.
"""

from typing import TYPE_CHECKING, Any, Protocol

import boto3
from botocore.exceptions import ClientError

from cordin.domain.builtins import ToolRules

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient


class ToolRulesStore(Protocol):
    def put(self, rules: ToolRules) -> None:
        """Store `rules` under `rules.name`, if not stored already."""
        ...

    def get(self, name: str) -> ToolRules | None: ...


class DynamoToolRules:
    def __init__(self, client: "DynamoDBClient", table: str) -> None:
        self._client, self._table = client, table

    def put(self, rules: ToolRules) -> None:
        try:
            self._client.put_item(
                TableName=self._table,
                Item={"pk": {"S": rules.name}, "rules": {"S": rules.canonical()}},
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            # Already stored: the name is the content's hash, so it is the same item.
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    def get(self, name: str) -> ToolRules | None:
        item: dict[str, Any] = self._client.get_item(
            TableName=self._table, Key={"pk": {"S": name}}, ConsistentRead=True
        ).get("Item", {})
        if "rules" not in item:
            return None
        return ToolRules.model_validate_json(item["rules"]["S"])


def create_tool_rules(table: str, region: str) -> DynamoToolRules:
    return DynamoToolRules(boto3.client("dynamodb", region_name=region), table)
