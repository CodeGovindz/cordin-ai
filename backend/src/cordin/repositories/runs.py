"""Tenant-scoped storage for run records (PK = TENANT#<tenant>, SK = RUN#<run_id>).

Each run also has a row in its agent's list (PK = TENANT#<tenant>#RUNS#<agent>), written
with it and holding only the run's ID.
"""

import base64
import binascii
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.runs import RUN_RETENTION, Run, RunStatus
from cordin.repositories.agents import InvalidCursorError
from cordin.repositories.table import (
    PK,
    SK,
    TTL_ATTRIBUTE,
    run_sk,
    runs_by_agent_pk,
    runs_by_agent_sk,
    tenant_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef

_OPTIONAL_STR: Final = ("stop_reason", "error_code", "started_by", "deployment_id")
_LISTED_RE: Final = re.compile(r"^[0-9T:.+-]{19,40}#run_[0-9a-f]{32}$")


@dataclass(frozen=True, slots=True)
class RunPage:
    items: list[Run]
    next_cursor: str | None


def _encode_cursor(sort_key: str) -> str:
    return base64.urlsafe_b64encode(sort_key.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> str:
    """The sort key inside a cursor. The partition is never taken from the client."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        sort_key = base64.urlsafe_b64decode(padded).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise InvalidCursorError from exc
    if not _LISTED_RE.fullmatch(sort_key):
        raise InvalidCursorError
    return sort_key


class RunNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Run not found.")


class RunAlreadyFinishedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("Run has already finished.")


class RunRepository:
    def __init__(self, client: "DynamoDBClient", table_name: str) -> None:
        self._client = client
        self._table = table_name

    @staticmethod
    def _key(tenant_id: str, run_id: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: {"S": tenant_pk(tenant_id)}, SK: {"S": run_sk(run_id)}}

    def create(self, run: Run) -> None:
        item: dict[str, AttributeValueTypeDef] = {
            **self._key(run.tenant_id, run.id),
            "entity": {"S": "run"},
            "run_id": {"S": run.id},
            "tenant_id": {"S": run.tenant_id},
            "agent_id": {"S": run.agent_id},
            "agent_revision": {"N": str(run.agent_revision)},
            "kind": {"S": run.kind.value},
            "runner": {"S": run.runner},
            "status": {"S": run.status.value},
            "started_at": {"S": run.started_at.isoformat()},
            "input_tokens": {"N": "0"},
            "output_tokens": {"N": "0"},
            "cost_micro_usd": {"N": "0"},
            "usage_estimated": {"BOOL": False},
            TTL_ATTRIBUTE: {"N": str(int((run.started_at + RUN_RETENTION).timestamp()))},
        }
        if run.started_by is not None:
            item["started_by"] = {"S": run.started_by}
        if run.deployment_id is not None:
            item["deployment_id"] = {"S": run.deployment_id}
        if run.version is not None:
            item["version"] = {"N": str(run.version)}
        listed: dict[str, AttributeValueTypeDef] = {
            PK: {"S": runs_by_agent_pk(run.tenant_id, run.agent_id)},
            SK: {"S": runs_by_agent_sk(run.started_at.isoformat(), run.id)},
            "entity": {"S": "run_listing"},
            "run_id": {"S": run.id},
            TTL_ATTRIBUTE: item[TTL_ATTRIBUTE],
        }
        self._client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": item,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {"Put": {"TableName": self._table, "Item": listed}},
            ]
        )

    def list_for_agent(
        self, tenant_id: str, agent_id: str, *, limit: int, cursor: str | None = None
    ) -> RunPage:
        """Newest first."""
        partition = runs_by_agent_pk(tenant_id, agent_id)
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk",
            "ExpressionAttributeNames": {"#pk": PK},
            "ExpressionAttributeValues": {":pk": {"S": partition}},
            "ScanIndexForward": False,
            "Limit": limit,
            "ConsistentRead": True,
        }
        if cursor is not None:
            params["ExclusiveStartKey"] = {
                PK: {"S": partition},
                SK: {"S": _decode_cursor(cursor)},
            }
        response = self._client.query(**params)
        runs: list[Run] = []
        for listed in response.get("Items", []):
            try:
                runs.append(self.get(tenant_id, listed["run_id"]["S"]))
            except RunNotFoundError:
                continue  # expired between the two reads
        last = response.get("LastEvaluatedKey")
        return RunPage(runs, _encode_cursor(last[SK]["S"]) if last else None)

    def finish(
        self,
        tenant_id: str,
        run_id: str,
        *,
        status: RunStatus,
        ended_at: datetime,
        input_tokens: int,
        output_tokens: int,
        cost_micro_usd: int = 0,
        usage_estimated: bool = False,
        stop_reason: str | None = None,
        error_code: str | None = None,
    ) -> None:
        """Record the outcome once. A second finish (e.g. a retry after a disconnect)
        is rejected so the first, authoritative outcome is never overwritten."""
        names = {"#status": "status"}
        values: dict[str, AttributeValueTypeDef] = {
            ":status": {"S": status.value},
            ":running": {"S": RunStatus.RUNNING.value},
            ":ended": {"S": ended_at.isoformat()},
            ":in": {"N": str(input_tokens)},
            ":out": {"N": str(output_tokens)},
            ":cost": {"N": str(cost_micro_usd)},
            ":estimated": {"BOOL": usage_estimated},
        }
        sets = [
            "#status = :status",
            "ended_at = :ended",
            "input_tokens = :in",
            "output_tokens = :out",
            "cost_micro_usd = :cost",
            "usage_estimated = :estimated",
        ]
        for attr, value in (("stop_reason", stop_reason), ("error_code", error_code)):
            if value is not None:
                sets.append(f"{attr} = :{attr}")
                values[f":{attr}"] = {"S": value}
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, run_id),
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression="attribute_exists(PK) AND #status = :running",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                if exc.response.get("Item"):
                    raise RunAlreadyFinishedError from exc
                raise RunNotFoundError from exc
            raise

    def get(self, tenant_id: str, run_id: str) -> Run:
        resp = self._client.get_item(
            TableName=self._table, Key=self._key(tenant_id, run_id), ConsistentRead=True
        )
        item = resp.get("Item")
        if item is None:
            raise RunNotFoundError
        data: dict[str, Any] = {
            "id": item["run_id"]["S"],
            "tenant_id": item["tenant_id"]["S"],
            "agent_id": item["agent_id"]["S"],
            "agent_revision": int(item["agent_revision"]["N"]),
            "kind": item["kind"]["S"],
            "runner": item["runner"]["S"],
            "status": item["status"]["S"],
            "started_at": item["started_at"]["S"],
            "input_tokens": int(item["input_tokens"]["N"]),
            "output_tokens": int(item["output_tokens"]["N"]),
            # Records written before Task 6 have neither attribute.
            "cost_micro_usd": int(item["cost_micro_usd"]["N"]) if "cost_micro_usd" in item else 0,
            "usage_estimated": item.get("usage_estimated", {}).get("BOOL", False),
        }
        if "ended_at" in item:
            data["ended_at"] = item["ended_at"]["S"]
        if "version" in item:
            data["version"] = int(item["version"]["N"])
        for attr in _OPTIONAL_STR:
            if attr in item:
                data[attr] = item[attr]["S"]
        return Run.model_validate(data)
