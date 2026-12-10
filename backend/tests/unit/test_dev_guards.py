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


@pytest.mark.parametrize("env", [Environment.DEV, Environment.PROD])
def test_without_sign_in_configured_nothing_is_reachable(
    env: Environment,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    unreachable_dynamodb: "DynamoDBClient",
) -> None:
    # The old X-Dev-Tenant-Id header is gone in every environment. Storage is unreachable:
    # a 401 proves the request stopped before any DB call.
    app = create_app(
        Settings(env=env), bedrock_runtime=bedrock_stub[0], dynamodb=unreachable_dynamodb
    )
    with TestClient(app) as client:
        response = client.get("/v1/agents", headers={"X-Dev-Tenant-Id": "acme"})

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Authentication is not configured."


def test_prod_requires_https_redirect_when_sign_in_is_configured() -> None:
    with pytest.raises(ValidationError, match="https in prod"):
        Settings(
            env=Environment.PROD,
            auth_user_pool_id="us-east-1_Abc123",
            auth_client_id="abc123",
            auth_domain_url="https://x.auth.us-east-1.amazoncognito.com",
            auth_redirect_uri="http://example.com/auth/callback",
        )


def test_auth_settings_are_all_or_nothing() -> None:
    with pytest.raises(ValidationError, match="go together"):
        Settings(auth_user_pool_id="us-east-1_Abc123")


def test_user_pool_must_be_in_the_configured_region() -> None:
    with pytest.raises(ValidationError, match="different region"):
        Settings(
            auth_user_pool_id="eu-west-1_Abc123",
            auth_client_id="abc123",
            auth_domain_url="https://x.auth.eu-west-1.amazoncognito.com",
        )
