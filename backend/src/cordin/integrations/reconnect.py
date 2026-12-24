"""Reconnect requests for catalog connectors (Task 10c2, ADR-0004d).

AgentCore keeps a member's OAuth token after they revoke it at the provider, and asks for
consent only when it holds none (Task 10c F57). A member asks Cordin to reconnect; this
writes a one-use flag the tool-filter interceptor consumes on their next tool call of
that connector, adding `forceAuthentication` so AgentCore drops the dead token and
asks for consent again; the member connects on the Consent Portal.

The flags live in `cordin-<stage>-reconnect` in AWS (the tool-filter stack), because the
interceptor runs in AWS. Key: `<member sub>#<catalog id>`; `expires_at` is an epoch second
(DynamoDB TTL removes stale items later; the interceptor ignores expired ones at once).
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

import boto3

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

RECONNECT_TTL: Final = timedelta(minutes=10)


class ReconnectRequests(Protocol):
    def request(self, user_sub: str, catalog_id: str) -> datetime:
        """Record the member's request; returns when it expires."""
        ...


class DynamoReconnectRequests:
    def __init__(self, client: "DynamoDBClient", table: str, clock: Callable[[], datetime]) -> None:
        self._client, self._table, self._clock = client, table, clock

    def request(self, user_sub: str, catalog_id: str) -> datetime:
        expires = self._clock() + RECONNECT_TTL
        self._client.put_item(
            TableName=self._table,
            Item={
                "pk": {"S": f"{user_sub}#{catalog_id}"},
                "expires_at": {"N": str(int(expires.timestamp()))},
            },
        )
        return expires


def create_reconnect_requests(
    table: str, region: str, clock: Callable[[], datetime]
) -> DynamoReconnectRequests:
    """A client for the real AWS table, never DynamoDB Local: the interceptor reads it."""
    return DynamoReconnectRequests(boto3.client("dynamodb", region_name=region), table, clock)
