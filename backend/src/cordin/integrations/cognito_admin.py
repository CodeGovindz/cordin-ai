"""Admin operations on Cognito user profiles, for account linking (ADR-0003 decision 7).

These calls are signed with the backend's IAM role, never with a user's token. Only the
linking flow in `services/auth.py` uses them, after it has checked who is asking.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_cognito_idp import CognitoIdentityProviderClient

GOOGLE = "Google"  # the provider name in the pool (AuthStack)
GOOGLE_EMAIL = "custom:google_email"


@dataclass(frozen=True, slots=True)
class LinkedIdentity:
    provider: str
    user_id: str


@dataclass(frozen=True, slots=True)
class DirectoryUser:
    username: str
    sub: str
    status: str
    created_at: datetime
    identities: tuple[LinkedIdentity, ...]


class UserNotFoundError(Exception):
    pass


class DirectoryError(Exception):
    """Cognito refused an admin call. The message is Cognito's error code."""


class UserDirectory(Protocol):
    def get_user(self, username: str) -> DirectoryUser: ...
    def delete_user(self, username: str) -> None: ...
    def link_provider(self, destination_username: str, provider: str, user_id: str) -> None: ...
    def unlink_provider(self, provider: str, user_id: str) -> None: ...
    def delete_attributes(self, username: str, names: list[str]) -> None: ...


def parse_identities(raw: Any) -> tuple[LinkedIdentity, ...]:
    """The `identities` value: a JSON string on profiles, a list in ID tokens."""
    items = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(items, list):
        return ()
    return tuple(
        LinkedIdentity(provider=str(i["providerName"]), user_id=str(i["userId"]))
        for i in items
        if isinstance(i, dict) and "providerName" in i and "userId" in i
    )


class CognitoUserDirectory:
    def __init__(self, idp: "CognitoIdentityProviderClient", user_pool_id: str) -> None:
        self._idp = idp
        self._pool = user_pool_id

    def get_user(self, username: str) -> DirectoryUser:
        try:
            resp = self._idp.admin_get_user(UserPoolId=self._pool, Username=username)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "UserNotFoundException":
                raise UserNotFoundError(username) from None
            raise DirectoryError(exc.response["Error"]["Code"]) from None
        attrs = {a["Name"]: a.get("Value", "") for a in resp.get("UserAttributes", [])}
        created = resp["UserCreateDate"]
        return DirectoryUser(
            username=resp["Username"],
            sub=attrs["sub"],
            status=str(resp.get("UserStatus", "")),
            created_at=created if created.tzinfo else created.replace(tzinfo=UTC),
            identities=parse_identities(attrs.get("identities")),
        )

    def delete_user(self, username: str) -> None:
        self._call(self._idp.admin_delete_user, UserPoolId=self._pool, Username=username)

    def link_provider(self, destination_username: str, provider: str, user_id: str) -> None:
        self._call(
            self._idp.admin_link_provider_for_user,
            UserPoolId=self._pool,
            DestinationUser={
                "ProviderName": "Cognito",
                "ProviderAttributeValue": destination_username,
            },
            SourceUser={
                "ProviderName": provider,
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": user_id,
            },
        )

    def unlink_provider(self, provider: str, user_id: str) -> None:
        self._call(
            self._idp.admin_disable_provider_for_user,
            UserPoolId=self._pool,
            User={
                "ProviderName": provider,
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": user_id,
            },
        )

    def delete_attributes(self, username: str, names: list[str]) -> None:
        self._call(
            self._idp.admin_delete_user_attributes,
            UserPoolId=self._pool,
            Username=username,
            UserAttributeNames=names,
        )

    @staticmethod
    def _call(fn: Any, **kwargs: Any) -> None:
        try:
            fn(**kwargs)
        except ClientError as exc:
            raise DirectoryError(exc.response["Error"]["Code"]) from None
