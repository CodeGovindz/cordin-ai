"""DynamoDB client construction."""

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

from cordin.core.config import Settings

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

# DynamoDB Local accepts any credentials; its access key may contain only letters and
# digits. Settings guarantee the endpoint is loopback and never used in production.
_LOCAL_KEY = "local"


def create_dynamodb_client(settings: Settings) -> "DynamoDBClient":
    config = Config(
        region_name=settings.aws_region,
        retries={"max_attempts": 3, "mode": "standard"},
        connect_timeout=3,
        read_timeout=10,
    )
    if settings.dynamodb_endpoint_url is not None:
        return boto3.session.Session(
            aws_access_key_id=_LOCAL_KEY, aws_secret_access_key=_LOCAL_KEY
        ).client("dynamodb", endpoint_url=settings.dynamodb_endpoint_url, config=config)
    return boto3.session.Session().client("dynamodb", config=config)
