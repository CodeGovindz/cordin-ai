"""CognitoUserDirectory sends exactly the admin requests R2c used, and maps errors."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from cordin.integrations.cognito_admin import (
    CognitoUserDirectory,
    DirectoryError,
    LinkedIdentity,
    UserNotFoundError,
)
from tests.conftest import _without_aws_config

POOL = "us-east-1_TestPool1"


@pytest.fixture
def stubbed(tmp_path: Path) -> Iterator[tuple[CognitoUserDirectory, Stubber]]:
    with _without_aws_config(tmp_path):
        idp = boto3.session.Session(
            aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1"
        ).client("cognito-idp")
    with Stubber(idp) as stub:
        yield CognitoUserDirectory(idp, POOL), stub
        stub.assert_no_pending_responses()


def test_get_user_parses_identities(stubbed: tuple[CognitoUserDirectory, Stubber]) -> None:
    directory, stub = stubbed
    created = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    stub.add_response(
        "admin_get_user",
        {
            "Username": "google_123",
            "UserStatus": "EXTERNAL_PROVIDER",
            "UserCreateDate": created,
            "UserAttributes": [
                {"Name": "sub", "Value": "0f5e2b1c-1111-4222-8333-944455556666"},
                {
                    "Name": "identities",
                    "Value": '[{"userId":"123","providerName":"Google","providerType":"Google"}]',
                },
            ],
        },
        {"UserPoolId": POOL, "Username": "google_123"},
    )

    user = directory.get_user("google_123")

    assert user.identities == (LinkedIdentity("Google", "123"),)
    assert (user.status, user.created_at) == ("EXTERNAL_PROVIDER", created)


def test_missing_user_is_user_not_found(stubbed: tuple[CognitoUserDirectory, Stubber]) -> None:
    directory, stub = stubbed
    stub.add_client_error("admin_get_user", "UserNotFoundException")

    with pytest.raises(UserNotFoundError):
        directory.get_user("nobody")


def test_link_uses_cognito_subject(stubbed: tuple[CognitoUserDirectory, Stubber]) -> None:
    directory, stub = stubbed
    stub.add_response(
        "admin_link_provider_for_user",
        {},
        {
            "UserPoolId": POOL,
            "DestinationUser": {"ProviderName": "Cognito", "ProviderAttributeValue": "u-1"},
            "SourceUser": {
                "ProviderName": "Google",
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": "123",
            },
        },
    )

    directory.link_provider("u-1", "Google", "123")


def test_unlink_and_attribute_cleanup(stubbed: tuple[CognitoUserDirectory, Stubber]) -> None:
    directory, stub = stubbed
    stub.add_response(
        "admin_disable_provider_for_user",
        {},
        {
            "UserPoolId": POOL,
            "User": {
                "ProviderName": "Google",
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": "123",
            },
        },
    )
    stub.add_response(
        "admin_delete_user_attributes",
        {},
        {"UserPoolId": POOL, "Username": "u-1", "UserAttributeNames": ["custom:google_email"]},
    )

    directory.unlink_provider("Google", "123")
    directory.delete_attributes("u-1", ["custom:google_email"])


def test_cognito_refusal_becomes_directory_error(
    stubbed: tuple[CognitoUserDirectory, Stubber],
) -> None:
    directory, stub = stubbed
    stub.add_client_error("admin_link_provider_for_user", "InvalidParameterException")

    with pytest.raises(DirectoryError, match="InvalidParameterException"):
        directory.link_provider("u-1", "Google", "123")
