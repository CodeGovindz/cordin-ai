"""Google sign-in and account linking end to end (Task 5c, ADR-0003 decisions 7-9).

The fake directory follows the Cognito behaviour R2c measured: a Google sign-in creates a
`google_<id>` profile, linking refuses an identity that has a profile, and a linked
identity signs in as the linked account.
"""

from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.api.security import CSRF_HEADER, LOGIN_COOKIE, SESSION_COOKIE
from cordin.core.config import Settings
from cordin.integrations.cognito_admin import GOOGLE, GOOGLE_EMAIL, LinkedIdentity
from cordin.main import create_app
from cordin.repositories.sessions import SessionRepository
from cordin.repositories.workspaces import WorkspaceRepository
from tests.support.auth import (
    FakeClock,
    FakeCognito,
    SignedIn,
    browser,
    build_auth_service,
    sign_in,
)
from tests.support.dynamodb import TABLE, LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

GOOGLE_ID = "105526750385661101888"
GMAIL = "owner@gmail.example"


def state_of(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


def google_sign_in(app: FastAPI, cognito: FakeCognito, google_id: str = GOOGLE_ID) -> TestClient:
    client = browser(app)
    started = client.get("/auth/login", params={"provider": "google", "return_to": "/v1/me"})
    assert started.status_code == 302
    url = started.headers["location"]
    code = cognito.approve_google(url, google_id=google_id, email=GMAIL)
    done = client.get("/auth/callback", params={"code": code, "state": state_of(url)})
    assert done.status_code == 303, done.text
    client.headers[CSRF_HEADER] = client.get("/v1/me").json()["session"]["csrf_token"]
    return client


def link(user: SignedIn, cognito: FakeCognito, google_id: str = GOOGLE_ID) -> TestClient:
    """The signed-in user links Google; returns the client with the final response."""
    started = user.client.post("/v1/me/identities/google", params={"return_to": "/settings"})
    assert started.status_code == 200, started.text
    url = started.json()["redirect_url"]
    code = cognito.approve_google(url, google_id=google_id, email=GMAIL)
    user.client.response = user.client.get(  # type: ignore[attr-defined]
        "/auth/callback", params={"code": code, "state": state_of(url)}
    )
    return user.client


# ----------------------------------------------------------------- Google sign-in


def test_login_with_google_goes_straight_to_google(api: TestClient) -> None:
    resp = api.get("/auth/login", params={"provider": "google"})

    assert resp.status_code == 302
    assert parse_qs(urlparse(resp.headers["location"]).query)["identity_provider"] == [GOOGLE]


def test_unknown_provider_is_rejected(api: TestClient) -> None:
    assert api.get("/auth/login", params={"provider": "github"}).status_code == 422


def test_google_off_means_no_google_sign_in(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    service = build_auth_service(
        cognito,
        SessionRepository(dynamodb_local.client, TABLE),
        WorkspaceRepository(dynamodb_local.client, TABLE),
        idle=timedelta(hours=8),
        absolute=timedelta(days=7),
        google=False,
    )
    app = create_app(
        settings,
        bedrock_runtime=bedrock_stub[0],
        dynamodb=dynamodb_local.client,
        auth_service=service,
    )
    resp = browser(app).get("/auth/login", params={"provider": "google"})

    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "provider_not_available")


def test_first_google_sign_in_is_its_own_account(auth_app: FastAPI, cognito: FakeCognito) -> None:
    client = google_sign_in(auth_app, cognito)

    me = client.get("/v1/me").json()
    profile = cognito.directory.users[f"google_{GOOGLE_ID}"]
    assert me["user"] == {"id": profile.sub, "email": GMAIL}  # from custom:google_email
    assert me["default_workspace_id"].startswith("ws-")
    assert "email" not in profile.attributes  # Google's email never lands on `email`
    assert client.get("/v1/me/identities").json() == {"password": False, "google": True}


def test_google_only_account_cannot_link_or_unlink(auth_app: FastAPI, cognito: FakeCognito) -> None:
    client = google_sign_in(auth_app, cognito)

    assert client.post("/v1/me/identities/google").status_code == 409
    assert client.delete("/v1/me/identities/google").status_code == 409


# ----------------------------------------------------------------- linking


def test_link_google_then_google_signs_in_as_the_same_account(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    session_before = user.client.cookies[SESSION_COOKIE]
    native = cognito.directory.by_sub(user.sub)
    assert native is not None
    native_email = native.attributes["email"]

    client = link(user, cognito)
    done = client.response  # type: ignore[attr-defined]

    assert done.status_code == 303
    assert done.headers["location"] == "/settings"
    assert SESSION_COOKIE not in done.headers.get("set-cookie", "")  # session unchanged
    assert client.cookies[SESSION_COOKIE] == session_before
    assert f"google_{GOOGLE_ID}" not in cognito.directory.users  # the fresh profile is gone
    assert native.identities == [LinkedIdentity(GOOGLE, GOOGLE_ID)]
    assert client.get("/v1/me/identities").json() == {"password": True, "google": True}
    assert cognito.revoked_families  # the linking sign-in's tokens were revoked

    again = google_sign_in(auth_app, cognito).get("/v1/me").json()
    assert again["user"]["id"] == user.sub
    assert again["default_workspace_id"] == user.tenant_id
    # R2c F19 fix: the linked Google sign-in did not rename the account.
    assert again["user"]["email"] == native_email
    assert native.attributes["email"] == native_email
    assert native.attributes[GOOGLE_EMAIL] == GMAIL


def test_linking_when_already_linked_changes_nothing(user: SignedIn, cognito: FakeCognito) -> None:
    link(user, cognito)
    calls = len(cognito.directory.calls)

    done = link(user, cognito).response  # type: ignore[attr-defined]

    assert done.status_code == 303
    assert "delete_user" not in cognito.directory.calls[calls:]


def test_google_account_with_its_own_profile_is_never_deleted(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito, clock: FakeClock
) -> None:
    """A Google account that already signed in on its own may own agents and runs."""
    google_sign_in(auth_app, cognito)
    clock.advance(timedelta(hours=1))

    done = link(user, cognito).response  # type: ignore[attr-defined]

    assert (done.status_code, done.json()["error"]["code"]) == (409, "link_refused")
    assert f"google_{GOOGLE_ID}" in cognito.directory.users
    assert "delete_user" not in cognito.directory.calls


def test_google_account_linked_to_someone_else_is_refused(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    other = sign_in(auth_app, cognito)
    link(other, cognito)

    done = link(user, cognito).response  # type: ignore[attr-defined]

    assert done.status_code == 409
    other_profile = cognito.directory.by_sub(other.sub)
    assert other_profile is not None
    assert other_profile.identities == [LinkedIdentity(GOOGLE, GOOGLE_ID)]


def test_linking_must_finish_in_the_browser_that_started_it(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    started = user.client.post("/v1/me/identities/google")
    url = started.json()["redirect_url"]
    code = cognito.approve_google(url, google_id=GOOGLE_ID, email=GMAIL)
    # Same login cookie, but a different signed-in account.
    intruder = sign_in(auth_app, cognito).client
    intruder.cookies.set(LOGIN_COOKIE, state_of(url))

    resp = intruder.get("/auth/callback", params={"code": code, "state": state_of(url)})

    assert resp.status_code == 409
    for profile in cognito.directory.users.values():
        assert profile.sub == profile.username or profile.username.startswith("google_")
        if profile.username != f"google_{GOOGLE_ID}":
            assert profile.identities == []


def test_link_and_unlink_need_csrf(user: SignedIn) -> None:
    del user.client.headers[CSRF_HEADER]

    assert user.client.post("/v1/me/identities/google").status_code == 403
    assert user.client.delete("/v1/me/identities/google").status_code == 403


# ----------------------------------------------------------------- unlinking


def test_unlink_removes_the_identity_and_the_copied_email(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    link(user, cognito)
    google_sign_in(auth_app, cognito)  # copies the Gmail address onto the account
    native = cognito.directory.by_sub(user.sub)
    assert native is not None
    assert GOOGLE_EMAIL in native.attributes

    resp = user.client.delete("/v1/me/identities/google")

    assert resp.status_code == 204
    assert native.identities == []
    assert GOOGLE_EMAIL not in native.attributes  # R2c F20
    assert user.client.get("/v1/me/identities").json() == {"password": True, "google": False}
    # R2c F21: the next Google sign-in is a new, separate account.
    fresh = google_sign_in(auth_app, cognito).get("/v1/me").json()
    assert fresh["user"]["id"] != user.sub


def test_unlink_when_not_linked_is_404(user: SignedIn) -> None:
    resp = user.client.delete("/v1/me/identities/google")

    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "not_linked")


@pytest.mark.parametrize("path", ["/v1/me/identities"])
def test_deleted_account_ends_the_session(user: SignedIn, cognito: FakeCognito, path: str) -> None:
    del cognito.directory.users[user.sub]

    resp = user.client.get(path)

    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "session_ended")
    assert user.client.get("/v1/me").status_code == 401
