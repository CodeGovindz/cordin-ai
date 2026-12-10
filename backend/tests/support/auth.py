"""An offline Cognito for tests.

`FakeCognito` answers the token and revoke endpoints through httpx2's MockTransport and
signs real RS256 JWTs with a throwaway key, so tests run the production HTTP client and
token verification unchanged. It models what our code depends on: one-time codes bound
to PKCE and the redirect URI, refresh-token rotation, revocation and disabled users.
"""

import base64
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.api.security import CSRF_HEADER
from cordin.integrations.cognito import (
    CognitoConfig,
    CognitoOAuth,
    StaticSigningKeys,
    TokenVerifier,
)
from cordin.repositories.sessions import SessionRepository
from cordin.services.auth import AuthService

REGION = "us-east-1"
POOL_ID = "us-east-1_TestPool1"
CLIENT_ID = "testbffclient0000000000001"
CLIENT_SECRET = "test-client-secret"  # noqa: S105 (a fake, for the fake Cognito)
DOMAIN = "https://cordin-test.auth.us-east-1.amazoncognito.com"
REDIRECT_URI = "http://localhost:8000/auth/callback"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}"
ACCESS_TTL = timedelta(minutes=15)
KID = "test-key-1"

_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**data, "kid": kid, "alg": "RS256", "use": "sig"}


JWKS = {"keys": [_jwk(_private_key, KID)]}


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def sign(claims: dict[str, Any], *, kid: str = KID, other_key: bool = False) -> str:
    key = _other_key if other_key else _private_key
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


@dataclass
class _Code:
    sub: str
    email: str
    nonce: str
    challenge: str
    redirect_uri: str


@dataclass
class _Refresh:
    sub: str
    email: str
    family: str


@dataclass
class FakeCognito:
    clock: FakeClock
    codes: dict[str, _Code] = field(default_factory=dict)
    refresh_tokens: dict[str, _Refresh] = field(default_factory=dict)
    revoked_families: set[str] = field(default_factory=set)
    disabled_users: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    # Test switches.
    unavailable: bool = False
    id_token_nonce: str | None = None  # overrides the nonce put in the next ID token
    wrong_signing_key: bool = False  # sign tokens with a key the pool does not publish
    issued: list[str] = field(default_factory=list)  # every token handed out

    # ------------------------------------------------------------------ the "user"

    def approve(self, authorize_url: str, *, sub: str, email: str) -> str:
        """What Cognito does after the user signs in on its page: returns the code."""
        query = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        assert query["client_id"] == CLIENT_ID
        assert query["code_challenge_method"] == "S256"
        assert "cordin-gateway/invoke" in query["scope"].split()
        code = secrets.token_urlsafe(24)
        self.codes[code] = _Code(
            sub=sub,
            email=email,
            nonce=query["nonce"],
            challenge=query["code_challenge"],
            redirect_uri=query["redirect_uri"],
        )
        return code

    # ------------------------------------------------------------------ endpoints

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request.url.path)
        if self.unavailable:
            return httpx2.Response(503)
        expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {expected}":
            return httpx2.Response(400, json={"error": "invalid_client"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/oauth2/token":
            return self._token(form)
        if request.url.path == "/oauth2/revoke":
            entry = self.refresh_tokens.get(form.get("token", ""))
            if entry is not None:
                self.revoked_families.add(entry.family)
            return httpx2.Response(200)
        return httpx2.Response(404)

    def _token(self, form: dict[str, str]) -> httpx2.Response:
        invalid = httpx2.Response(400, json={"error": "invalid_grant"})
        if form.get("grant_type") == "authorization_code":
            code = self.codes.pop(form.get("code", ""), None)
            if code is None or code.redirect_uri != form.get("redirect_uri"):
                return invalid
            verifier = form.get("code_verifier", "")
            digest = hashlib.sha256(verifier.encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != code.challenge:
                return invalid
            family = uuid.uuid4().hex
            return self._issue(code.sub, code.email, family, nonce=code.nonce, with_id=True)
        if form.get("grant_type") == "refresh_token":
            entry = self.refresh_tokens.pop(form.get("refresh_token", ""), None)
            if (
                entry is None
                or entry.family in self.revoked_families
                or entry.sub in self.disabled_users
            ):
                return invalid
            return self._issue(entry.sub, entry.email, entry.family, nonce=None, with_id=False)
        return httpx2.Response(400, json={"error": "unsupported_grant_type"})

    def _issue(
        self, sub: str, email: str, family: str, *, nonce: str | None, with_id: bool
    ) -> httpx2.Response:
        now = int(self.clock().timestamp())
        exp = now + int(ACCESS_TTL.total_seconds())
        refresh = secrets.token_urlsafe(32)
        self.refresh_tokens[refresh] = _Refresh(sub=sub, email=email, family=family)
        bad = self.wrong_signing_key
        body: dict[str, Any] = {
            "access_token": sign(
                {
                    "iss": ISSUER,
                    "sub": sub,
                    "client_id": CLIENT_ID,
                    "token_use": "access",
                    "scope": "openid email profile cordin-gateway/invoke",
                    "iat": now,
                    "exp": exp,
                },
                other_key=bad,
            ),
            "expires_in": int(ACCESS_TTL.total_seconds()),
            "token_type": "Bearer",
            # Rotation is on in AuthStack: every refresh returns a new refresh token.
            "refresh_token": refresh,
        }
        if with_id:
            body["id_token"] = sign(
                {
                    "iss": ISSUER,
                    "sub": sub,
                    "aud": CLIENT_ID,
                    "token_use": "id",
                    "email": email,
                    "email_verified": True,
                    "nonce": self.id_token_nonce or nonce,
                    "iat": now,
                    "exp": exp,
                },
                other_key=bad,
            )
        self.issued += [v for k, v in body.items() if k.endswith("_token") and k != "token_type"]
        return httpx2.Response(200, json=body)


def build_auth_service(
    fake: FakeCognito, sessions: SessionRepository, *, idle: timedelta, absolute: timedelta
) -> AuthService:
    config = CognitoConfig(
        region=REGION,
        user_pool_id=POOL_ID,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        domain_url=DOMAIN,
        redirect_uri=REDIRECT_URI,
        post_logout_uri="http://localhost:8000/",
    )
    return AuthService(
        CognitoOAuth(config, httpx2.Client(transport=fake.transport())),
        TokenVerifier(
            issuer=ISSUER, client_id=CLIENT_ID, keys=StaticSigningKeys(JWKS), clock=fake.clock
        ),
        sessions,
        idle_timeout=idle,
        absolute_timeout=absolute,
        clock=fake.clock,
    )


# ---------------------------------------------------------------------- browser helpers


def browser(app: FastAPI) -> TestClient:
    """A browser on https, so Secure cookies are kept and sent."""
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


@dataclass
class SignedIn:
    client: TestClient
    sub: str
    tenant_id: str
    csrf: str


def sign_in(
    app: FastAPI, fake: FakeCognito, *, sub: str | None = None, email: str | None = None
) -> SignedIn:
    """The whole browser flow: /auth/login -> Cognito -> /auth/callback -> /v1/me. The
    client then sends the CSRF header on every request, like the frontend will."""
    sub = sub or str(uuid.uuid4())
    client = browser(app)
    started = client.get("/auth/login")
    assert started.status_code == 302, started.text
    code = fake.approve(
        started.headers["location"], sub=sub, email=email or f"{sub[:8]}@example.com"
    )
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
    done = client.get("/auth/callback", params={"code": code, "state": state})
    assert done.status_code == 303, done.text
    me = client.get("/v1/me")
    assert me.status_code == 200, me.text
    body = me.json()
    client.headers[CSRF_HEADER] = body["session"]["csrf_token"]
    return SignedIn(
        client=client, sub=sub, tenant_id=body["tenant_id"], csrf=body["session"]["csrf_token"]
    )
