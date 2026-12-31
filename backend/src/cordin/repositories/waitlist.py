"""The waitlist. It belongs to no workspace: only the public sign-up writes it, and only
the owner's script reads it.

- `WAITLIST` / `EMAIL#<email>`: one entry per address.
- `WAITLIST#DAYS` / `DAY#<yyyy-mm-dd>`: how many joined that day, for the cap.
"""

from datetime import UTC, timedelta
from typing import TYPE_CHECKING, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ServiceBusyError, TooManyRequestsError
from cordin.domain.waitlist import MAX_NEW_PER_DAY, WaitlistEntry
from cordin.repositories.table import (
    PK,
    SK,
    TTL_ATTRIBUTE,
    WAITLIST_DAYS_PK,
    WAITLIST_PK,
    WAITLIST_SK_PREFIX,
    waitlist_day_sk,
    waitlist_sk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef

_COUNT_KEPT: Final = timedelta(days=7)


class WaitlistFullError(TooManyRequestsError):
    code = "waitlist_full"

    def __init__(self) -> None:
        super().__init__("The waitlist has had many requests today. Please try again tomorrow.")


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


class WaitlistRepository:
    def __init__(
        self, client: "DynamoDBClient", table_name: str, *, daily_cap: int = MAX_NEW_PER_DAY
    ) -> None:
        self._client = client
        self._table = table_name
        self._cap = daily_cap

    def add(self, entry: WaitlistEntry) -> bool:
        """Store a new address. False if it is listed already, which changes nothing."""
        day = entry.joined_at.astimezone(UTC).date().isoformat()
        expires = int((entry.joined_at + _COUNT_KEPT).timestamp())
        try:
            self._client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self._table,
                            "Key": {PK: _s(WAITLIST_DAYS_PK), SK: _s(waitlist_day_sk(day))},
                            "UpdateExpression": "ADD joined :one SET #ttl = :ttl",
                            "ConditionExpression": "attribute_not_exists(joined) OR joined < :cap",
                            "ExpressionAttributeNames": {"#ttl": TTL_ATTRIBUTE},
                            "ExpressionAttributeValues": {
                                ":one": {"N": "1"},
                                ":cap": {"N": str(self._cap)},
                                ":ttl": {"N": str(expires)},
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": {
                                PK: _s(WAITLIST_PK),
                                SK: _s(waitlist_sk(entry.email)),
                                "data": _s(entry.model_dump_json()),
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            reasons = [r.get("Code") for r in exc.response.get("CancellationReasons", [])]
            # The cap first: at the cap a known and an unknown address answer alike.
            if reasons[:1] == ["ConditionalCheckFailed"]:
                raise WaitlistFullError() from exc
            if reasons[1:2] == ["ConditionalCheckFailed"]:
                return False
            raise ServiceBusyError("The waitlist is busy. Please try again.") from exc
        return True

    def list(self) -> list[WaitlistEntry]:
        found: list[WaitlistEntry] = []
        pages = self._client.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="PK = :pk AND begins_with(SK, :prefix)",
            ExpressionAttributeValues={
                ":pk": _s(WAITLIST_PK),
                ":prefix": _s(WAITLIST_SK_PREFIX),
            },
        )
        for page in pages:
            found += [WaitlistEntry.model_validate_json(i["data"]["S"]) for i in page["Items"]]
        return sorted(found, key=lambda e: e.joined_at)

    def remove(self, email: str) -> bool:
        removed = self._client.delete_item(
            TableName=self._table,
            Key={PK: _s(WAITLIST_PK), SK: _s(waitlist_sk(email))},
            ReturnValues="ALL_OLD",
        )
        return "Attributes" in removed
