"""Sign-in, sessions and sign-out end to end: browser -> API -> fake Cognito (real HTTP
client and token verification) -> DynamoDB Local. ADR-0003 decision 2."""

import logging
import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.api.auth import NOT_INVITED
from cordin.api.security import CSRF_HEADER, LOGIN_COOKIE, SESSION_COOKIE
from cordin.repositories.sessions import SessionRepository, secret_hash
from cordin.services.auth import safe_return_to
from tests.support.agents import spec_payload
from tests.support.auth import FakeClock, FakeCognito, SignedIn, browser, sign_in
from tests.support.dynamodb import LocalDynamo


def start_login(client: TestClient, return_to: str | None = None) -> tuple[str, str]:
    params = {"return_to": return_to} if return_to else {}
    resp = client.get("/auth/login", params=params)
    assert resp.status_code == 302
    url = resp.headers["location"]
    return url, parse_qs(urlparse(url).query)["state"][0]


def set_cookie_header(resp_headers: list[tuple[str, str]], name: str) -> str:
    return next(v for k, v in resp_headers if k.lower() == "set-cookie" and v.startswith(name))


# ----------------------------------------------------------------- sign-in


def test_sign_in_creates_a_session_and_no_token_reaches_the_browser(
    auth_app: FastAPI, cognito: FakeCognito
) -> None:
    client = browser(auth_app)
    url, state = start_login(client)
    code = cognito.approve(url, sub="0f5e2b1c-1111-4222-8333-944455556666", email="a@example.com")
    done = client.get("/auth/callback", params={"code": code, "state": state})

    assert done.status_code == 303
    assert done.headers["location"] == "/"
    cookie = set_cookie_header(done.headers.multi_items(), SESSION_COOKIE)
    for attribute in ("HttpOnly", "Secure", "Path=/", "SameSite=lax"):
        assert attribute.lower() in cookie.lower()
    assert "domain=" not in cookie.lower()  # __Host- cookies must not set a domain

    me = client.get("/v1/me")
    assert me.status_code == 200
    body = me.json()
    assert body["user"] == {"id": "0f5e2b1c-1111-4222-8333-944455556666", "email": "a@example.com"}
    assert re.fullmatch(r"ws-[0-9a-f]{24}", body["default_workspace_id"])  # created at sign-in
    assert me.headers["cache-control"] == "no-store"

    seen = done.text + str(done.headers) + me.text + str(me.headers) + str(dict(client.cookies))
    assert cognito.issued
    assert not any(token in seen for token in cognito.issued)


def test_login_redirect_uses_pkce_nonce_and_the_gateway_scope(api: TestClient) -> None:
    resp = api.get("/auth/login")
    query = parse_qs(urlparse(resp.headers["location"]).query)

    assert resp.headers["location"].startswith(
        "https://cordin-test.auth.us-east-1.amazoncognito.com/oauth2/authorize?"
    )
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert query["nonce"][0]
    assert query["state"][0]
    assert query["scope"][0].split() == ["openid", "email", "profile", "cordin-gateway/invoke"]
    login_cookie = set_cookie_header(resp.headers.multi_items(), LOGIN_COOKIE)
    assert "httponly" in login_cookie.lower()
    assert "secure" in login_cookie.lower()
    assert "max-age=600" in login_cookie.lower()


def test_callback_from_another_browser_is_refused(auth_app: FastAPI, cognito: FakeCognito) -> None:
    """Login CSRF: an attacker's own `state` and `code`, opened in the victim's browser."""
    attacker, victim = browser(auth_app), browser(auth_app)
    url, state = start_login(attacker)
    code = cognito.approve(url, sub="a9a9a9a9-1111-4222-8333-944455556666", email="x@example.com")

    resp = victim.get("/auth/callback", params={"code": code, "state": state})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "login_failed"
    assert SESSION_COOKIE not in victim.cookies


def test_state_works_only_once(auth_app: FastAPI, cognito: FakeCognito) -> None:
    client = browser(auth_app)
    url, state = start_login(client)
    code = cognito.approve(url, sub="b1b1b1b1-1111-4222-8333-944455556666", email="b@example.com")
    assert client.get("/auth/callback", params={"code": code, "state": state}).status_code == 303
    client.cookies.set(LOGIN_COOKIE, state)  # replay the same state with its cookie

    again = client.get("/auth/callback", params={"code": code, "state": state})

    assert again.status_code == 400


def test_login_older_than_ten_minutes_is_refused(
    auth_app: FastAPI, cognito: FakeCognito, clock: FakeClock
) -> None:
    client = browser(auth_app)
    url, state = start_login(client)
    code = cognito.approve(url, sub="c1c1c1c1-1111-4222-8333-944455556666", email="c@example.com")
    clock.advance(timedelta(minutes=11))

    assert client.get("/auth/callback", params={"code": code, "state": state}).status_code == 400


@pytest.mark.parametrize("problem", ["nonce", "signature", "code"])
def test_unverifiable_sign_in_is_refused(
    auth_app: FastAPI, cognito: FakeCognito, problem: str
) -> None:
    client = browser(auth_app)
    url, state = start_login(client)
    code = cognito.approve(url, sub="d1d1d1d1-1111-4222-8333-944455556666", email="d@example.com")
    if problem == "nonce":
        cognito.id_token_nonce = "not-the-nonce-we-sent"  # noqa: S105 (a nonce)
    elif problem == "signature":
        cognito.wrong_signing_key = True
    else:
        code = "a-code-cognito-never-issued"

    resp = client.get("/auth/callback", params={"code": code, "state": state})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "login_failed"
    assert SESSION_COOKIE not in client.cookies


def test_cognito_down_during_sign_in_is_a_503(auth_app: FastAPI, cognito: FakeCognito) -> None:
    client = browser(auth_app)
    url, state = start_login(client)
    code = cognito.approve(url, sub="e1e1e1e1-1111-4222-8333-944455556666", email="e@example.com")
    cognito.unavailable = True

    resp = client.get("/auth/callback", params={"code": code, "state": state})

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "auth_unavailable"


def test_cancelled_sign_in(api: TestClient) -> None:
    resp = api.get("/auth/callback", params={"error": "access_denied"})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "login_failed"


def test_the_backend_knows_the_words_of_the_sign_up_trigger() -> None:
    trigger = Path(__file__).resolve().parents[3] / "infra/lambda/pre_signup/handler.py"
    assert f'NOT_INVITED = "{NOT_INVITED}"' in trigger.read_text()


@pytest.mark.parametrize(
    ("description", "message"),
    [
        (
            "PreSignUp failed with error Sign-up is by invitation only.. ",
            "Sign-up is by invitation only. Ask the owner to invite you.",
        ),
        ("<script>anything else</script>", "Sign-in was cancelled or failed. Start again."),
    ],
)
def test_an_uninvited_sign_up_is_told_so_and_nothing_is_echoed(
    api: TestClient, description: str, message: str
) -> None:
    resp = api.get(
        "/auth/callback", params={"error": "invalid_request", "error_description": description}
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == message


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/agents/agt_1?tab=runs", "/agents/agt_1?tab=runs"),
        ("//evil.example", "/"),
        ("/\\evil.example", "/"),
        ("https://evil.example/", "/"),
        ("javascript:alert(1)", "/"),
        ("/ok\nSet-Cookie: x=1", "/"),
        (None, "/"),
    ],
)
def test_return_to_stays_on_this_site(given: str | None, expected: str) -> None:
    assert safe_return_to(given) == expected


def test_return_to_is_followed_after_sign_in(auth_app: FastAPI, cognito: FakeCognito) -> None:
    client = browser(auth_app)
    url, state = start_login(client, return_to="/agents?x=1")
    code = cognito.approve(url, sub="f1f1f1f1-1111-4222-8333-944455556666", email="f@example.com")

    resp = client.get("/auth/callback", params={"code": code, "state": state})

    assert resp.headers["location"] == "/agents?x=1"


def test_sign_in_never_reuses_a_cookie_value_from_before(
    auth_app: FastAPI, cognito: FakeCognito
) -> None:
    """Session fixation: a value planted before sign-in must not become a session."""
    client = browser(auth_app)
    planted = "A" * 43
    client.cookies.set(SESSION_COOKIE, planted)
    url, state = start_login(client)
    code = cognito.approve(url, sub="a2a2a2a2-1111-4222-8333-944455556666", email="g@example.com")
    client.get("/auth/callback", params={"code": code, "state": state})

    # The jar now holds the planted value (no domain) and the server's (testserver).
    assert client.cookies.get(SESSION_COOKIE, domain="testserver") != planted
    fixated = browser(auth_app)
    fixated.cookies.set(SESSION_COOKIE, planted)
    assert fixated.get("/v1/me").status_code == 401


# ----------------------------------------------------------------- each request


@pytest.mark.parametrize(
    "value", ["", "short", "A" * 43, "not base64 at all !!!!!!!!!!!!!!!!!!!!!!!!!"]
)
def test_unknown_or_malformed_session_cookie_is_401(api: TestClient, value: str) -> None:
    api.cookies.set(SESSION_COOKIE, value)

    assert api.get("/v1/me").status_code == 401


def test_state_changing_requests_need_the_csrf_token(user: SignedIn) -> None:
    del user.client.headers[CSRF_HEADER]

    missing = user.client.post("/v1/agents", json=spec_payload())
    wrong = user.client.post("/v1/agents", json=spec_payload(), headers={CSRF_HEADER: "x" * 43})
    read = user.client.get("/v1/agents")
    right = user.client.post("/v1/agents", json=spec_payload(), headers={CSRF_HEADER: user.csrf})

    assert (missing.status_code, missing.json()["error"]["code"]) == (403, "csrf_failed")
    assert wrong.status_code == 403
    assert read.status_code == 200
    assert right.status_code == 201


def test_access_token_is_refreshed_and_the_refresh_token_rotated(
    user: SignedIn, cognito: FakeCognito, clock: FakeClock, sessions: SessionRepository
) -> None:
    session_hash = secret_hash(user.client.cookies[SESSION_COOKIE])
    before = sessions.get(session_hash)
    assert before is not None
    clock.advance(timedelta(minutes=14, seconds=30))  # inside the 60 s refresh margin

    assert user.client.get("/v1/me").status_code == 200

    after = sessions.get(session_hash)
    assert after is not None
    assert cognito.calls.count("/oauth2/token") == 2  # sign-in + one refresh
    assert after.refresh_token != before.refresh_token
    assert after.access_token != before.access_token
    assert after.access_expires_at > before.access_expires_at
    assert after.version == before.version + 1


def test_session_ends_when_cognito_refuses_the_refresh(
    user: SignedIn, cognito: FakeCognito, clock: FakeClock, sessions: SessionRepository
) -> None:
    """E.g. the user was disabled in Cognito: we notice at the next refresh."""
    session_hash = secret_hash(user.client.cookies[SESSION_COOKIE])
    cognito.disabled_users.add(user.sub)
    clock.advance(timedelta(minutes=15))

    resp = user.client.get("/v1/me")

    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "session_ended"
    assert sessions.get(session_hash) is None


def test_cognito_down_during_refresh_is_503_and_keeps_the_session(
    user: SignedIn, cognito: FakeCognito, clock: FakeClock
) -> None:
    clock.advance(timedelta(minutes=15))
    cognito.unavailable = True
    assert user.client.get("/v1/me").status_code == 503

    cognito.unavailable = False
    assert user.client.get("/v1/me").status_code == 200


def test_racing_refreshes_keep_the_session(
    auth_app: FastAPI, user: SignedIn, clock: FakeClock, sessions: SessionRepository
) -> None:
    """Two requests refresh with the same refresh token; the second one's token was
    already rotated away. The session must survive, using the winner's tokens."""
    session_hash = secret_hash(user.client.cookies[SESSION_COOKIE])
    stale = sessions.get(session_hash)
    assert stale is not None
    clock.advance(timedelta(minutes=15))
    assert user.client.get("/v1/me").status_code == 200  # first request refreshes

    token = auth_app.state.auth.fresh_access_token(stale)  # second, with the old copy

    latest = sessions.get(session_hash)
    assert latest is not None
    assert token == latest.access_token


def test_idle_session_ends(user: SignedIn, clock: FakeClock) -> None:
    clock.advance(timedelta(hours=8, minutes=1))

    resp = user.client.get("/v1/me")

    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "session_ended")


def test_session_ends_after_seven_days_even_when_active(user: SignedIn, clock: FakeClock) -> None:
    for _ in range(23):  # 23 x 7 h = 161 h: active, inside the 168 h limit
        clock.advance(timedelta(hours=7))
        assert user.client.get("/v1/me").status_code == 200
    clock.advance(timedelta(hours=7))  # 168 h

    assert user.client.get("/v1/me").status_code == 401


# ----------------------------------------------------------------- sign-out


def test_sign_out_revokes_and_the_old_cookie_stops_working(
    user: SignedIn, cognito: FakeCognito, clock: FakeClock
) -> None:
    old_cookie = user.client.cookies[SESSION_COOKIE]

    resp = user.client.post("/auth/logout")

    assert resp.status_code == 200
    logout = urlparse(resp.json()["logout_url"])
    assert (logout.netloc, logout.path) == (
        "cordin-test.auth.us-east-1.amazoncognito.com",
        "/logout",
    )
    assert parse_qs(logout.query)["logout_uri"] == ["http://localhost:8000/"]
    assert "/oauth2/revoke" in cognito.calls
    assert cognito.revoked_families  # the refresh token family is dead at Cognito
    cleared = set_cookie_header(resp.headers.multi_items(), SESSION_COOKIE)
    assert "max-age=0" in cleared.lower()

    replay = browser(user.client.app)  # type: ignore[arg-type]
    replay.cookies.set(SESSION_COOKIE, old_cookie)
    assert replay.get("/v1/me").status_code == 401
    clock.advance(timedelta(minutes=15))
    assert replay.get("/v1/me").status_code == 401


def test_sign_out_needs_csrf(user: SignedIn) -> None:
    del user.client.headers[CSRF_HEADER]

    assert user.client.post("/auth/logout").status_code == 403
    assert user.client.get("/v1/me").status_code == 200  # still signed in


# ----------------------------------------------------------------- storage and logs


def test_table_stores_only_hashes_of_browser_values(
    auth_app: FastAPI, cognito: FakeCognito, dynamodb_local: LocalDynamo
) -> None:
    signed = sign_in(auth_app, cognito)
    raw = signed.client.cookies[SESSION_COOKIE]
    item = dynamodb_local.client.get_item(
        TableName="cordin-test",
        Key={"PK": {"S": f"SESSION#{secret_hash(raw)}"}, "SK": {"S": "SESSION"}},
    )["Item"]

    assert raw not in str(item)
    assert "expires_at_epoch" in item  # TTL attribute present


def test_no_token_or_cookie_value_is_logged(
    auth_app: FastAPI, cognito: FakeCognito, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    signed = sign_in(auth_app, cognito)
    clock.advance(timedelta(minutes=15))
    signed.client.get("/v1/me")
    raw = signed.client.cookies[SESSION_COOKIE]
    signed.client.post("/auth/logout")

    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "signed in" in logged
    assert "signed out" in logged
    for secret in [*cognito.issued, raw, signed.csrf]:
        assert secret not in logged


def test_post_logout_landing_page_exists(api: TestClient) -> None:
    """Cognito's logout redirect goes to `/`; it must not be a 404."""
    resp = api.get("/")

    assert resp.status_code == 200
    assert resp.json()["sign_in"] == "/auth/login"


@pytest.mark.parametrize(
    ("description", "reason"),
    [(f"PreSignUp failed with error {NOT_INVITED} (x)", "not_invited"), ("<script>", "failed")],
)
def test_the_hosted_app_gets_a_failed_sign_in_back(
    auth_app: FastAPI, api: TestClient, description: str, reason: str
) -> None:
    auth_app.state.settings = auth_app.state.settings.model_copy(
        update={"sign_in_page_url": "https://app.cordin.tech/login"}
    )
    response = api.get(
        "/auth/callback",
        params={"error": "invalid_request", "error_description": description},
        follow_redirects=False,
    )
    assert response.status_code == 303
    # Nothing from the address is repeated back.
    assert response.headers["location"] == f"https://app.cordin.tech/login?error={reason}"
    assert "__Host-cordin_session" not in response.headers.get("set-cookie", "")
