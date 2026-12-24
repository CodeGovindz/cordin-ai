"""Reconnecting a catalog connector (Task 10c2): a member asks for themselves only, and
the request is a one-use flag the tool-filter interceptor consumes (Task 10c F57)."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.integrations.reconnect import RECONNECT_TTL, DynamoReconnectRequests
from tests.conftest import make_auth_app
from tests.support.auth import FakeCognito, browser, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

NOW = datetime(2026, 12, 23, 17, 0, tzinfo=UTC)


class FakeReconnect:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    def request(self, user_sub: str, catalog_id: str) -> datetime:
        self.requests.append((user_sub, catalog_id))
        return NOW + RECONNECT_TTL


@pytest.fixture
def reconnect() -> FakeReconnect:
    return FakeReconnect()


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    reconnect: FakeReconnect,
) -> FastAPI:
    return make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito, reconnect=reconnect)


def test_a_member_asks_to_reconnect_their_own_account(
    app: FastAPI, cognito: FakeCognito, reconnect: FakeReconnect
) -> None:
    member = sign_in(app, cognito)
    r = member.client.post("/v1/me/connections/github/reconnect")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["connector"] == "github"
    assert datetime.fromisoformat(body["expires_at"]) == NOW + timedelta(minutes=10)
    assert "consent_required" in body["next_step"]
    assert reconnect.requests == [(member.sub, "github")]  # the caller, never a parameter


def test_unknown_connectors_are_refused(
    app: FastAPI, cognito: FakeCognito, reconnect: FakeReconnect
) -> None:
    member = sign_in(app, cognito)
    assert member.client.post("/v1/me/connections/slack/reconnect").status_code == 404
    assert member.client.post("/v1/me/connections/GitHub/reconnect").status_code == 422
    assert reconnect.requests == []


def test_it_needs_a_session_and_the_csrf_header(
    app: FastAPI, cognito: FakeCognito, reconnect: FakeReconnect
) -> None:
    assert browser(app).post("/v1/me/connections/github/reconnect").status_code == 401
    member = sign_in(app, cognito)
    del member.client.headers["X-CSRF-Token"]
    r = member.client.post("/v1/me/connections/github/reconnect")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "csrf_failed"
    assert reconnect.requests == []


def test_without_a_reconnect_table_it_is_unavailable(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    app = make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito)
    member = sign_in(app, cognito)
    r = member.client.post("/v1/me/connections/github/reconnect")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "reconnect_unavailable"


class RecordingDynamo:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def put_item(self, **kw: Any) -> dict[str, Any]:
        self.items.append(kw)
        return {}


def test_the_flag_is_keyed_by_member_and_connector_and_expires() -> None:
    client = RecordingDynamo()
    store = DynamoReconnectRequests(client, "cordin-dev-reconnect", lambda: NOW)  # type: ignore[arg-type]
    assert store.request("member-a", "github") == NOW + timedelta(minutes=10)
    [put] = client.items
    assert put["TableName"] == "cordin-dev-reconnect"
    assert put["Item"] == {
        "pk": {"S": "member-a#github"},
        "expires_at": {"N": str(int((NOW + timedelta(minutes=10)).timestamp()))},
    }
