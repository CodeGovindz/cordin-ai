"""DynamoDB Local for tests: one in-memory instance per test session."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from scripts.dynamodb_local import free_port, start

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

TABLE = "cordin-test"


@dataclass(frozen=True, slots=True)
class LocalDynamo:
    endpoint: str
    client: "DynamoDBClient"


def local_client(endpoint: str) -> "DynamoDBClient":
    return boto3.session.Session(
        aws_access_key_id="local", aws_secret_access_key="local", region_name="us-east-1"
    ).client(
        "dynamodb",
        endpoint_url=endpoint,
        config=Config(retries={"max_attempts": 2, "mode": "standard"}, read_timeout=10),
    )


@contextmanager
def running_dynamodb_local() -> Iterator[str]:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        local.stop()
