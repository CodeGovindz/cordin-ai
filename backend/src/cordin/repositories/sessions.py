"""Server-side sign-in state in the single table (ADR-0003 decision 2).

The browser holds only random values (a session ID, and during sign-in a `state`). Items
are keyed by their SHA-256, so the table alone cannot be replayed as cookies. Cognito
tokens live only here; DynamoDB encrypts the table at rest.
"""

import hashlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from cordin.repositories.table import (
    LOGIN_SK,
    PK,
    SESSION_SK,
    SK,
    TTL_ATTRIBUTE,
    login_pk,
    session_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef


def secret_hash(value: str) -> str:
    """The values are 256-bit random strings, so a plain SHA-256 cannot be reversed."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Session:
    session_hash: str
    user_sub: str
    email: str | None
    tenant_id: str  # the user's default workspace; requests may name another (5d)
    csrf_token: str = field(repr=False)
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    access_expires_at: datetime
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime  # absolute end; idle expiry is computed from last_seen_at
    version: int = 1
    # The Cognito username (`cognito:username`), which admin calls need. For password
    # users in an email-sign-in pool it is a UUID; for Google-only users `google_<id>`.
    username: str = ""
    # True only for an address Cognito verified (`email_verified`); a Google-only
    # account's display email (custom:google_email) is not. Invites need True.
    email_verified: bool = False


@dataclass(frozen=True, slots=True)
class PendingLogin:
    state_hash: str
    code_verifier: str = field(repr=False)
    nonce: str = field(repr=False)
    return_to: str
    expires_at: datetime
    started_at: datetime
    # "sign_in", or "link_google": add the Google identity to the session below.
    purpose: str = "sign_in"
    link_session_hash: str | None = None


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _ts(value: datetime) -> "AttributeValueTypeDef":
    return {"S": value.astimezone(UTC).isoformat()}


def _epoch(value: datetime) -> "AttributeValueTypeDef":
    return {"N": str(int(value.timestamp()))}


def _read_ts(item: dict[str, Any], name: str) -> datetime:
    return datetime.fromisoformat(item[name]["S"])


class SessionRepository:
    def __init__(self, client: "DynamoDBClient", table_name: str) -> None:
        self._client = client
        self._table = table_name

    # ------------------------------------------------------------------ sessions

    def create(self, session: Session) -> None:
        self._client.put_item(
            TableName=self._table,
            Item=self._to_item(session),
            # A collision on a 256-bit random value means a bug; never overwrite.
            ConditionExpression="attribute_not_exists(#pk)",
            ExpressionAttributeNames={"#pk": PK},
        )

    def get(self, session_hash: str) -> Session | None:
        resp = self._client.get_item(
            TableName=self._table, Key=self._session_key(session_hash), ConsistentRead=True
        )
        item = resp.get("Item")
        return self._from_item(item) if item else None

    def update(self, current: Session, **changes: Any) -> Session | None:
        """Write `changes` only if nobody else changed the session since `current` was
        read. Returns the new session, or None if it changed or no longer exists."""
        updated = replace(current, **changes, version=current.version + 1)
        try:
            self._client.put_item(
                TableName=self._table,
                Item=self._to_item(updated),
                ConditionExpression="#v = :expected",
                ExpressionAttributeNames={"#v": "version"},
                ExpressionAttributeValues={":expected": {"N": str(current.version)}},
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return updated

    def delete(self, session_hash: str) -> Session | None:
        resp = self._client.delete_item(
            TableName=self._table, Key=self._session_key(session_hash), ReturnValues="ALL_OLD"
        )
        old = resp.get("Attributes")
        return self._from_item(old) if old else None

    # ------------------------------------------------------------------ logins in progress

    def put_pending_login(self, login: PendingLogin) -> None:
        self._client.put_item(
            TableName=self._table,
            Item={
                PK: _s(login_pk(login.state_hash)),
                SK: _s(LOGIN_SK),
                "code_verifier": _s(login.code_verifier),
                "nonce": _s(login.nonce),
                "return_to": _s(login.return_to),
                "expires_at": _ts(login.expires_at),
                "started_at": _ts(login.started_at),
                "purpose": _s(login.purpose),
                **(
                    {"link_session_hash": _s(login.link_session_hash)}
                    if login.link_session_hash
                    else {}
                ),
                TTL_ATTRIBUTE: _epoch(login.expires_at),
            },
            ConditionExpression="attribute_not_exists(#pk)",
            ExpressionAttributeNames={"#pk": PK},
        )

    def take_pending_login(self, state_hash: str) -> PendingLogin | None:
        """Delete and return in one call, so a `state` works exactly once."""
        resp = self._client.delete_item(
            TableName=self._table,
            Key={PK: _s(login_pk(state_hash)), SK: _s(LOGIN_SK)},
            ReturnValues="ALL_OLD",
        )
        item = resp.get("Attributes")
        if not item:
            return None
        return PendingLogin(
            state_hash=state_hash,
            code_verifier=item["code_verifier"]["S"],
            nonce=item["nonce"]["S"],
            return_to=item["return_to"]["S"],
            expires_at=_read_ts(item, "expires_at"),
            started_at=_read_ts(item, "started_at"),
            purpose=item["purpose"]["S"],
            link_session_hash=item["link_session_hash"]["S"]
            if "link_session_hash" in item
            else None,
        )

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _session_key(session_hash: str) -> dict[str, "AttributeValueTypeDef"]:
        return {PK: _s(session_pk(session_hash)), SK: _s(SESSION_SK)}

    def _to_item(self, s: Session) -> dict[str, "AttributeValueTypeDef"]:
        item: dict[str, AttributeValueTypeDef] = {
            **self._session_key(s.session_hash),
            "user_sub": _s(s.user_sub),
            "username": _s(s.username or s.user_sub),
            "email_verified": {"BOOL": s.email_verified},
            "tenant_id": _s(s.tenant_id),
            "csrf_token": _s(s.csrf_token),
            "access_token": _s(s.access_token),
            "refresh_token": _s(s.refresh_token),
            "access_expires_at": _ts(s.access_expires_at),
            "created_at": _ts(s.created_at),
            "last_seen_at": _ts(s.last_seen_at),
            "expires_at": _ts(s.expires_at),
            "version": {"N": str(s.version)},
            TTL_ATTRIBUTE: _epoch(s.expires_at),
        }
        if s.email is not None:
            item["email"] = _s(s.email)
        return item

    @staticmethod
    def _from_item(item: dict[str, Any]) -> Session:
        return Session(
            session_hash=item[PK]["S"].removeprefix("SESSION#"),
            user_sub=item["user_sub"]["S"],
            email=item["email"]["S"] if "email" in item else None,
            tenant_id=item["tenant_id"]["S"],
            csrf_token=item["csrf_token"]["S"],
            access_token=item["access_token"]["S"],
            refresh_token=item["refresh_token"]["S"],
            access_expires_at=_read_ts(item, "access_expires_at"),
            created_at=_read_ts(item, "created_at"),
            last_seen_at=_read_ts(item, "last_seen_at"),
            expires_at=_read_ts(item, "expires_at"),
            version=int(item["version"]["N"]),
            # Sessions created before Task 5c have no username; for password users it
            # equals the sub in this pool.
            username=item["username"]["S"] if "username" in item else item["user_sub"]["S"],
            email_verified=bool(item.get("email_verified", {}).get("BOOL", False)),
        )
