"""Development shortcuts must be impossible to use in production."""

from typing import TYPE_CHECKING

import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cordin.core.config import Environment, Settings
from cordin.main import create_app

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_dynamodb import DynamoDBClient


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://localhost:8000"])
def test_loopback_dynamodb_endpoint_allowed_outside_prod(url: str) -> None:
    assert Settings(env=Environment.DEV, dynamodb_endpoint_url=url).dynamodb_endpoint_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5:8000",
        "https://127.0.0.1:8000",
        "http://127.0.0.1.evil.com:8000",
        "http://localhost:8000/../x",
        "http://user@127.0.0.1:8000",
    ],
)
def test_non_loopback_dynamodb_endpoint_rejected(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(dynamodb_endpoint_url=url)


def test_dynamodb_local_endpoint_forbidden_in_prod() -> None:
    with pytest.raises(ValidationError, match="not allowed in prod"):
        Settings(env=Environment.PROD, dynamodb_endpoint_url="http://127.0.0.1:8000")


def test_dev_tenant_header_ignored_in_prod(
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber], unreachable_dynamodb: "DynamoDBClient"
) -> None:
    # Storage is unreachable: a 401 proves the request stopped before any DB call.
    app = create_app(
        Settings(env=Environment.PROD),
        bedrock_runtime=bedrock_stub[0],
        dynamodb=unreachable_dynamodb,
    )
    with TestClient(app) as client:
        response = client.get("/v1/agents", headers={"X-Dev-Tenant-Id": "acme"})

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Authentication is not configured."
