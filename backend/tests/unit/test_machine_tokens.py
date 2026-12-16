"""MachineTokens: client-credentials tokens for API key runs, cached (Task 8)."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx2
import pytest

from cordin.integrations.cognito import RUNTIME_SCOPE, IdentityProviderError, MachineTokens

DOMAIN = "https://cordin-dev-auth.auth.us-east-1.amazoncognito.com"


class Cognito:
    def __init__(self, *, status: int = 200, expires_in: int = 3600) -> None:
        self.status = status
        self.expires_in = expires_in
        self.requests: list[httpx2.Request] = []
        self._lock = threading.Lock()

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        with self._lock:
            self.requests.append(request)
            n = len(self.requests)
        if self.status != 200:
            return httpx2.Response(self.status, json={"error": "invalid_client"})
        return httpx2.Response(
            200,
            json={
                "access_token": f"token-{n}",
                "expires_in": self.expires_in,
                "token_type": "Bearer",
            },
        )


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def tokens(cognito: Cognito, clock: Clock) -> MachineTokens:
    return MachineTokens(
        domain_url=DOMAIN,
        client_id="invoker",
        client_secret="s3cret",
        http=httpx2.Client(transport=httpx2.MockTransport(cognito.handle)),
        clock=clock,
    )


def test_requests_a_client_credentials_token_with_the_runtime_scope() -> None:
    cognito = Cognito()

    assert tokens(cognito, Clock()).token() == "token-1"

    [request] = cognito.requests
    assert str(request.url) == f"{DOMAIN}/oauth2/token"
    body: dict[str, Any] = dict(httpx2.QueryParams(request.content.decode()))
    assert body == {"grant_type": "client_credentials", "scope": RUNTIME_SCOPE}
    assert request.headers["authorization"].startswith("Basic ")


def test_caches_until_two_minutes_before_expiry() -> None:
    cognito, clock = Cognito(expires_in=3600), Clock()
    source = tokens(cognito, clock)

    assert source.token() == "token-1"
    clock.now += 3600 - 121
    assert source.token() == "token-1"
    clock.now += 2
    assert source.token() == "token-2"
    assert len(cognito.requests) == 2


def test_concurrent_runs_share_one_request() -> None:
    cognito = Cognito()
    source = tokens(cognito, Clock())

    with ThreadPoolExecutor(max_workers=8) as pool:
        got = list(pool.map(lambda _: source.token(), range(8)))

    assert set(got) == {"token-1"}
    assert len(cognito.requests) == 1


def test_refusal_is_reported_without_the_secret() -> None:
    source = tokens(Cognito(status=400), Clock())

    with pytest.raises(IdentityProviderError) as err:
        source.token()

    assert err.value.rejected is True
    assert "s3cret" not in str(err.value)
    assert "s3cret" not in repr(source)
