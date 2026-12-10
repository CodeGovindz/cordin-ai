"""Sign-in, sessions and sign-out for the backend-for-frontend (ADR-0003 decision 2).

Flow:
1. `begin_login` stores a one-time `state` with the PKCE verifier and OIDC nonce, and
   returns Cognito's authorize URL. The browser also gets `state` in a cookie, which binds
   the callback to the browser that started it (login CSRF).
2. `complete_login` consumes the state, exchanges the code, verifies the ID and access
   tokens, and creates a server-side session. A fresh session ID every time: an earlier
   cookie value never becomes a signed-in session (session fixation).
3. `authenticate` resolves the session cookie on each request. It enforces idle and
   absolute expiry, and refreshes the access token shortly before it expires. That also
   ends the session soon after Cognito disables the user or revokes the token.
4. `logout` deletes the session and revokes the refresh token at Cognito.
"""

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Final

from cordin.core.errors import AppError, UnauthenticatedError
from cordin.domain.identity import personal_tenant_id
from cordin.integrations.cognito import (
    CognitoOAuth,
    IdentityProviderError,
    InvalidTokenError,
    TokenVerifier,
    pkce_challenge,
)
from cordin.repositories.sessions import PendingLogin, Session, SessionRepository, secret_hash

logger = logging.getLogger("cordin.auth")

LOGIN_TTL: Final = timedelta(minutes=10)
REFRESH_MARGIN: Final = timedelta(seconds=60)
TOUCH_INTERVAL: Final = timedelta(minutes=5)  # idle tracking without a write per request
# 32 random bytes, URL-safe base64 without padding.
_RANDOM_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")
# Same-site relative paths only: "/x", never "//host" or "/\host" (open redirect).
_RETURN_TO_RE: Final = re.compile(r"^/(?![/\\])[A-Za-z0-9\-._~!$&'()*+,;=:@%/?]{0,511}$")


class LoginFailedError(AppError):
    code = "login_failed"


class AuthUnavailableError(AppError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "auth_unavailable"


class SessionEndedError(UnauthenticatedError):
    code = "session_ended"


@dataclass(frozen=True, slots=True)
class LoginStart:
    state: str = field(repr=False)
    redirect_url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LoginResult:
    session_id: str = field(repr=False)
    return_to: str
    max_age_seconds: int


def _random_token() -> str:
    return secrets.token_urlsafe(32)


def safe_return_to(value: str | None) -> str:
    if value and "\\" not in value and _RETURN_TO_RE.fullmatch(value):
        return value
    return "/"


class AuthService:
    def __init__(
        self,
        oauth: CognitoOAuth,
        verifier: TokenVerifier,
        sessions: SessionRepository,
        *,
        idle_timeout: timedelta,
        absolute_timeout: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._oauth = oauth
        self._verifier = verifier
        self._sessions = sessions
        self._idle = idle_timeout
        self._absolute = absolute_timeout
        self._clock = clock

    @property
    def logout_url(self) -> str:
        return self._oauth.logout_url()

    @property
    def absolute_timeout(self) -> timedelta:
        return self._absolute

    # ------------------------------------------------------------------ sign-in

    def begin_login(self, return_to: str | None) -> LoginStart:
        state, verifier, nonce = _random_token(), secrets.token_urlsafe(64), _random_token()
        self._sessions.put_pending_login(
            PendingLogin(
                state_hash=secret_hash(state),
                code_verifier=verifier,
                nonce=nonce,
                return_to=safe_return_to(return_to),
                expires_at=self._clock() + LOGIN_TTL,
            )
        )
        url = self._oauth.authorize_url(
            state=state, nonce=nonce, code_challenge=pkce_challenge(verifier)
        )
        return LoginStart(state=state, redirect_url=url)

    def complete_login(self, *, state: str, state_cookie: str | None, code: str) -> LoginResult:
        if not (
            state_cookie
            and _RANDOM_TOKEN_RE.fullmatch(state)
            and hmac.compare_digest(state, state_cookie)
        ):
            raise LoginFailedError("This sign-in did not start in this browser. Start again.")
        pending = self._sessions.take_pending_login(secret_hash(state))
        now = self._clock()
        if pending is None or now > pending.expires_at:
            raise LoginFailedError("This sign-in expired or was already used. Start again.")

        try:
            tokens = self._oauth.exchange_code(code, pending.code_verifier)
        except IdentityProviderError as exc:
            if exc.rejected:
                raise LoginFailedError("Sign-in was rejected. Start again.") from None
            logger.warning("code exchange failed", extra={"reason": str(exc)})
            raise AuthUnavailableError("Sign-in is unavailable. Try again shortly.") from None
        if tokens.id_token is None or tokens.refresh_token is None:
            raise AuthUnavailableError("Sign-in returned an incomplete response.")

        try:
            identity = self._verifier.verify_id_token(tokens.id_token, nonce=pending.nonce)
            access = self._verifier.verify_access_token(tokens.access_token)
            if access["sub"] != identity["sub"]:
                raise InvalidTokenError("ID and access tokens name different users")
            tenant_id = personal_tenant_id(str(identity["sub"]))
        except (InvalidTokenError, ValueError) as exc:
            logger.warning("sign-in token rejected", extra={"reason": str(exc)})
            raise LoginFailedError("Sign-in could not be verified. Start again.") from None

        session_id = _random_token()
        email = identity.get("email")
        self._sessions.create(
            Session(
                session_hash=secret_hash(session_id),
                user_sub=str(identity["sub"]),
                # Only a verified address is shown as the user's email.
                email=str(email) if email and identity.get("email_verified") is True else None,
                tenant_id=tenant_id,
                csrf_token=_random_token(),
                access_token=tokens.access_token,
                refresh_token=tokens.refresh_token,
                access_expires_at=datetime.fromtimestamp(int(access["exp"]), UTC),
                created_at=now,
                last_seen_at=now,
                expires_at=now + self._absolute,
            )
        )
        logger.info("signed in", extra={"user_sub": identity["sub"]})
        return LoginResult(
            session_id=session_id,
            return_to=pending.return_to,
            max_age_seconds=int(self._absolute.total_seconds()),
        )

    # ------------------------------------------------------------------ each request

    def authenticate(self, session_id: str) -> Session:
        if not _RANDOM_TOKEN_RE.fullmatch(session_id):
            raise SessionEndedError("Sign in to continue.")
        session_hash = secret_hash(session_id)
        session = self._sessions.get(session_hash)
        if session is None:
            raise SessionEndedError("Sign in to continue.")
        now = self._clock()
        if now >= session.expires_at or now - session.last_seen_at > self._idle:
            self._sessions.delete(session_hash)
            raise SessionEndedError("Your session has ended. Sign in again.")
        if session.access_expires_at - now <= REFRESH_MARGIN:
            return self._refresh(session, now)
        if now - session.last_seen_at >= TOUCH_INTERVAL:
            return self._sessions.update(session, last_seen_at=now) or self._reload(session)
        return session

    def fresh_access_token(self, session: Session) -> str:
        """The user's Cognito access token with at least a minute left (Task 8 sends it
        to the harness)."""
        now = self._clock()
        if session.access_expires_at - now <= REFRESH_MARGIN:
            session = self._refresh(session, now)
        return session.access_token

    @staticmethod
    def csrf_matches(session: Session, supplied: str | None) -> bool:
        return supplied is not None and hmac.compare_digest(session.csrf_token, supplied)

    # ------------------------------------------------------------------ sign-out

    def logout(self, session: Session) -> str:
        self._sessions.delete(session.session_hash)
        try:
            self._oauth.revoke(session.refresh_token)
        except IdentityProviderError as exc:
            # The session is already gone here; the token expires on its own.
            logger.warning("refresh token revocation failed", extra={"reason": str(exc)})
        logger.info("signed out", extra={"user_sub": session.user_sub})
        return self._oauth.logout_url()

    # ------------------------------------------------------------------ internals

    def _reload(self, session: Session) -> Session:
        latest = self._sessions.get(session.session_hash)
        if latest is None:
            raise SessionEndedError("Your session has ended. Sign in again.")
        return latest

    def _refresh(self, session: Session, now: datetime) -> Session:
        try:
            tokens = self._oauth.refresh(session.refresh_token)
        except IdentityProviderError as exc:
            if not exc.rejected:
                logger.warning("token refresh failed", extra={"reason": str(exc)})
                raise AuthUnavailableError("Sign-in is unavailable. Try again shortly.") from None
            # Another request may have rotated the token first; use its result if so.
            latest = self._sessions.get(session.session_hash)
            if latest is not None and latest.version != session.version:
                return latest
            self._sessions.delete(session.session_hash)
            logger.info("session ended by Cognito", extra={"user_sub": session.user_sub})
            raise SessionEndedError("Your session has ended. Sign in again.") from None
        try:
            claims = self._verifier.verify_access_token(tokens.access_token)
            if claims["sub"] != session.user_sub:
                raise InvalidTokenError("refreshed token names a different user")
        except InvalidTokenError as exc:
            logger.warning("refreshed token rejected", extra={"reason": str(exc)})
            raise AuthUnavailableError("Sign-in could not be verified.") from None
        logger.info(
            "access token refreshed",
            extra={
                "user_sub": session.user_sub,
                "refresh_token_rotated": tokens.refresh_token not in (None, session.refresh_token),
            },
        )
        updated = self._sessions.update(
            session,
            access_token=tokens.access_token,
            # The client rotates refresh tokens: keep the new one (AuthStack).
            refresh_token=tokens.refresh_token or session.refresh_token,
            access_expires_at=datetime.fromtimestamp(int(claims["exp"]), UTC),
            last_seen_at=now,
        )
        return updated or self._reload(session)
