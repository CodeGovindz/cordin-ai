"""Cognito as our OAuth 2.0 / OpenID Connect provider (ADR-0003).

`CognitoOAuth` makes the HTTP calls a confidential client makes: build the authorize URL,
exchange a code (with PKCE), refresh (the app client rotates refresh tokens, so the
response carries a new one) and revoke. `TokenVerifier` checks every token Cognito
returns before we trust it: RS256 signature against the pool's published keys, issuer,
client, token use and expiry.

Tokens never appear in exceptions, reprs or logs.
"""

import base64
import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlencode

import httpx2
import jwt
from jwt import PyJWKClient, PyJWKSet

if TYPE_CHECKING:
    from mypy_boto3_cognito_idp import CognitoIdentityProviderClient

SCOPES: Final = ("openid", "email", "profile", "cordin-gateway/invoke")  # R2b F11
_ALGORITHMS: Final = ["RS256"]
_LEEWAY_SECONDS: Final = 10
_TIMEOUT: Final = httpx2.Timeout(10.0, connect=5.0)


@dataclass(frozen=True, slots=True)
class CognitoConfig:
    region: str
    user_pool_id: str
    client_id: str
    client_secret: str = field(repr=False)
    domain_url: str
    redirect_uri: str
    post_logout_uri: str

    @property
    def issuer(self) -> str:
        return f"https://cognito-idp.{self.region}.amazonaws.com/{self.user_pool_id}"

    @property
    def jwks_url(self) -> str:
        return f"{self.issuer}/.well-known/jwks.json"


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: str = field(repr=False)
    expires_in: int
    id_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)


class IdentityProviderError(Exception):
    """A call to Cognito failed. `rejected` means Cognito refused the grant (bad or
    revoked code or refresh token); otherwise Cognito was unreachable or misbehaved."""

    def __init__(self, message: str, *, rejected: bool) -> None:
        super().__init__(message)
        self.rejected = rejected


class InvalidTokenError(Exception):
    """A token failed verification. The message names the check, never the token."""


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class CognitoOAuth:
    def __init__(self, config: CognitoConfig, http: httpx2.Client) -> None:
        self._config = config
        self._http = http

    @property
    def config(self) -> CognitoConfig:
        return self._config

    def authorize_url(
        self,
        *,
        state: str,
        nonce: str,
        code_challenge: str,
        identity_provider: str | None = None,
    ) -> str:
        params = {
            "response_type": "code",
            "client_id": self._config.client_id,
            "redirect_uri": self._config.redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if identity_provider is not None:
            # Skips Cognito's page and goes straight to that provider.
            params["identity_provider"] = identity_provider
        return f"{self._config.domain_url}/oauth2/authorize?{urlencode(params)}"

    def logout_url(self) -> str:
        """Ends Cognito's own sign-in session too, so the next login asks again."""
        query = urlencode(
            {"client_id": self._config.client_id, "logout_uri": self._config.post_logout_uri}
        )
        return f"{self._config.domain_url}/logout?{query}"

    def exchange_code(self, code: str, verifier: str) -> TokenSet:
        return self._token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._config.redirect_uri,
                "code_verifier": verifier,
            }
        )

    def refresh(self, refresh_token: str) -> TokenSet:
        return self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def revoke(self, refresh_token: str) -> None:
        """Revoking a refresh token also invalidates the access tokens issued from it."""
        response = self._post("/oauth2/revoke", {"token": refresh_token})
        if response.status_code != 200:
            raise IdentityProviderError(
                f"revoke returned {response.status_code}", rejected=response.status_code == 400
            )

    # ------------------------------------------------------------------ internals

    def _post(self, path: str, data: dict[str, str]) -> httpx2.Response:
        try:
            return self._http.post(
                f"{self._config.domain_url}{path}",
                data=data,
                auth=httpx2.BasicAuth(self._config.client_id, self._config.client_secret),
                timeout=_TIMEOUT,
            )
        except httpx2.HTTPError as exc:
            # The exception names the URL only; request bodies hold the secrets.
            raise IdentityProviderError(
                f"Cognito {path} unreachable: {type(exc).__name__}", rejected=False
            ) from None

    def _token(self, data: dict[str, str]) -> TokenSet:
        response = self._post("/oauth2/token", data)
        body = _json_object(response)
        if response.status_code != 200:
            error = str(body.get("error", "")) if body else ""
            # invalid_grant: expired, used or revoked code or refresh token.
            raise IdentityProviderError(
                f"token endpoint returned {response.status_code} {error}".strip(),
                rejected=response.status_code == 400 and error == "invalid_grant",
            )
        access, expires_in = body.get("access_token"), body.get("expires_in")
        if not isinstance(access, str) or not isinstance(expires_in, int):
            raise IdentityProviderError("token response is missing fields", rejected=False)
        id_token, refresh = body.get("id_token"), body.get("refresh_token")
        return TokenSet(
            access_token=access,
            expires_in=expires_in,
            id_token=id_token if isinstance(id_token, str) else None,
            refresh_token=refresh if isinstance(refresh, str) else None,
        )


def _json_object(response: httpx2.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------- verification


class SigningKeys(Protocol):
    def key_for(self, token: str) -> Any: ...


class JwksSigningKeys:
    """The pool's published keys, fetched over HTTPS and cached by PyJWT."""

    def __init__(self, jwks_url: str) -> None:
        self._client = PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, timeout=10)

    def key_for(self, token: str) -> Any:
        try:
            return self._client.get_signing_key_from_jwt(token).key
        except jwt.PyJWKClientError as exc:
            raise InvalidTokenError(f"no matching signing key: {type(exc).__name__}") from None


class StaticSigningKeys:
    """A fixed key set (tests)."""

    def __init__(self, jwks: dict[str, Any]) -> None:
        self._keys = {k.key_id: k.key for k in PyJWKSet.from_dict(jwks).keys}

    def key_for(self, token: str) -> Any:
        kid = jwt.get_unverified_header(token).get("kid")
        if kid not in self._keys:
            raise InvalidTokenError("no matching signing key")
        return self._keys[kid]


class TokenVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        keys: SigningKeys,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._issuer = issuer
        self._client_id = client_id
        self._keys = keys
        self._clock = clock

    def verify_id_token(self, token: str, *, nonce: str) -> dict[str, Any]:
        claims = self._decode(token, audience=self._client_id)
        if claims.get("token_use") != "id":
            raise InvalidTokenError("not an ID token")
        if claims.get("nonce") != nonce:
            raise InvalidTokenError("nonce mismatch")
        return claims

    def verify_access_token(self, token: str) -> dict[str, Any]:
        # Cognito access tokens carry client_id and no aud (R2a F2).
        claims = self._decode(token, audience=None)
        if claims.get("token_use") != "access":
            raise InvalidTokenError("not an access token")
        if claims.get("client_id") != self._client_id:
            raise InvalidTokenError("issued to another client")
        return claims

    def _decode(self, token: str, *, audience: str | None) -> dict[str, Any]:
        try:
            key = self._keys.key_for(token)
            # Signature, algorithm, issuer and audience by PyJWT. Times below, against our
            # clock (PyJWT reads the system clock, which tests cannot move).
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=_ALGORITHMS,
                issuer=self._issuer,
                audience=audience,
                options={
                    "require": ["exp", "iat", "iss", "sub", "token_use"],
                    "verify_aud": audience is not None,
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.PyJWTError as exc:
            raise InvalidTokenError(f"token rejected: {type(exc).__name__}") from None
        now = self._clock().timestamp()
        exp, iat = claims["exp"], claims["iat"]
        if not isinstance(exp, int) or not isinstance(iat, int):
            raise InvalidTokenError("exp and iat must be integers")
        if exp <= now - _LEEWAY_SECONDS:
            raise InvalidTokenError("token expired")
        if iat > now + _LEEWAY_SECONDS:
            raise InvalidTokenError("token issued in the future")
        return claims


# ---------------------------------------------------------------------- machine tokens

RUNTIME_SCOPE: Final = "cordin-runtime/invoke"
_MACHINE_TOKEN_MARGIN: Final = 120  # seconds of validity a cached token must still have


class MachineTokens:
    """Client-credentials access tokens from the `cordin-invoker` app client, for runs
    started with an API key (Task 8 decision 1, ADR-0007): a key has no user token, and
    harnesses accept only JWTs. Cognito bills each token request, so one token is cached
    and shared until two minutes before it expires. Tokens never leave the backend."""

    def __init__(
        self,
        *,
        domain_url: str,
        client_id: str,
        client_secret: str,
        http: httpx2.Client,
        clock: Callable[[], float],
    ) -> None:
        self._url = f"{domain_url}/oauth2/token"
        self._auth = httpx2.BasicAuth(client_id, client_secret)
        self._http = http
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0

    def __repr__(self) -> str:
        return "MachineTokens(...)"

    def token(self) -> str:
        with self._lock:  # one request at a time, so concurrent runs share one token
            now = self._clock()
            if self._token is not None and self._expires_at - now > _MACHINE_TOKEN_MARGIN:
                return self._token
            try:
                response = self._http.post(
                    self._url,
                    data={"grant_type": "client_credentials", "scope": RUNTIME_SCOPE},
                    auth=self._auth,
                    timeout=_TIMEOUT,
                )
            except httpx2.HTTPError as exc:
                raise IdentityProviderError(
                    f"Cognito /oauth2/token unreachable: {type(exc).__name__}", rejected=False
                ) from None
            body = _json_object(response)
            access, expires_in = body.get("access_token"), body.get("expires_in")
            if response.status_code != 200 or not isinstance(access, str):
                raise IdentityProviderError(
                    f"machine token request returned {response.status_code} "
                    f"{body.get('error', '')}".strip(),
                    rejected=response.status_code == 400,
                )
            if not isinstance(expires_in, int) or expires_in <= _MACHINE_TOKEN_MARGIN:
                raise IdentityProviderError("machine token lifetime too short", rejected=False)
            self._token, self._expires_at = access, now + expires_in
            return access


# ---------------------------------------------------------------------- client secret


def load_client_secret(
    idp: "CognitoIdentityProviderClient", user_pool_id: str, client_id: str
) -> str:
    """Read the app client's secret from Cognito. It stays in process memory only."""
    client = idp.describe_user_pool_client(UserPoolId=user_pool_id, ClientId=client_id)
    secret = client["UserPoolClient"].get("ClientSecret")
    if not secret:
        raise RuntimeError("the configured app client has no secret; it must be confidential")
    return secret
