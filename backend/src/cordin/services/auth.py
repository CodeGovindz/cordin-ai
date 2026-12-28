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

Linking Google to a signed-in password account (ADR-0003 decision 7, R2c F18): Cognito
links only an identity that has no profile yet, so the Google sign-in started by
`begin_google_link` first creates one. `complete_login` then checks that this profile was
created by that very sign-in, deletes it and links the Google identity to the signed-in
account. A profile that existed before, which may own data, is never deleted.
"""

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Final

from cordin.core.errors import AppError, UnauthenticatedError
from cordin.domain.compiler import WORKSPACE_CLAIM
from cordin.domain.identity import is_cognito_sub
from cordin.integrations.cognito import (
    CognitoOAuth,
    IdentityProviderError,
    InvalidTokenError,
    TokenVerifier,
    pkce_challenge,
)
from cordin.integrations.cognito_admin import (
    GOOGLE,
    GOOGLE_EMAIL,
    DirectoryError,
    DirectoryUser,
    LinkedIdentity,
    UserDirectory,
    UserNotFoundError,
    parse_identities,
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


class LinkRefusedError(AppError):
    status_code = HTTPStatus.CONFLICT
    code = "link_refused"


class NotLinkedError(AppError):
    status_code = HTTPStatus.NOT_FOUND
    code = "not_linked"


class ProviderDisabledError(AppError):
    status_code = HTTPStatus.NOT_FOUND
    code = "provider_not_available"


# Profiles Cognito creates for Google sign-ins; lower case in a case-insensitive pool.
_GOOGLE_PROFILE_PREFIX: Final = "google_"
# Clock difference allowed between us and Cognito when checking a profile's age.
_CREATION_SKEW: Final = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class LoginStart:
    state: str = field(repr=False)
    redirect_url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LoginResult:
    """A new session (`session_id` set), or Google linked to the existing one (`None`)."""

    session_id: str | None = field(repr=False)
    return_to: str
    max_age_seconds: int


def _random_token() -> str:
    return secrets.token_urlsafe(32)


def _display_email(identity: dict[str, object]) -> tuple[str | None, bool]:
    """(email, verified). A Cognito-verified email, else for Google-only accounts the
    Google address (which never becomes the profile's `email`, R2c F19), unverified."""
    email = identity.get("email")
    if email and identity.get("email_verified") is True:
        return str(email), True
    google_email = identity.get(GOOGLE_EMAIL)
    linked = parse_identities(identity.get("identities"))
    if google_email and any(i.provider == GOOGLE for i in linked):
        return str(google_email), False
    return None, False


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
        provision: "Callable[[str, str | None], str]",
        directory: UserDirectory | None = None,
        google_enabled: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        # (user_sub, email) -> the user's default workspace, created on first sign-in.
        self._provision = provision
        self._directory = directory
        self._google = google_enabled and directory is not None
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

    @property
    def google_enabled(self) -> bool:
        return self._google

    # ------------------------------------------------------------------ sign-in

    def begin_login(self, return_to: str | None, *, provider: str | None = None) -> LoginStart:
        if provider is None:
            return self._start(return_to, identity_provider=None)
        if provider != "google" or not self._google:
            raise ProviderDisabledError("That sign-in method is not available.")
        return self._start(return_to, identity_provider=GOOGLE)

    def begin_google_link(self, session: Session, return_to: str | None) -> LoginStart:
        if not self._google:
            raise ProviderDisabledError("Google sign-in is not available.")
        if session.username.lower().startswith(_GOOGLE_PROFILE_PREFIX):
            raise LinkRefusedError("Sign in with your email and password to link Google.")
        return self._start(
            return_to,
            identity_provider=GOOGLE,
            purpose="link_google",
            link_session_hash=session.session_hash,
        )

    def _start(
        self,
        return_to: str | None,
        *,
        identity_provider: str | None,
        purpose: str = "sign_in",
        link_session_hash: str | None = None,
    ) -> LoginStart:
        state, verifier, nonce = _random_token(), secrets.token_urlsafe(64), _random_token()
        now = self._clock()
        self._sessions.put_pending_login(
            PendingLogin(
                state_hash=secret_hash(state),
                code_verifier=verifier,
                nonce=nonce,
                return_to=safe_return_to(return_to),
                expires_at=now + LOGIN_TTL,
                started_at=now,
                purpose=purpose,
                link_session_hash=link_session_hash,
            )
        )
        url = self._oauth.authorize_url(
            state=state,
            nonce=nonce,
            code_challenge=pkce_challenge(verifier),
            identity_provider=identity_provider,
        )
        return LoginStart(state=state, redirect_url=url)

    def complete_login(
        self,
        *,
        state: str,
        state_cookie: str | None,
        code: str,
        session_cookie: str | None = None,
    ) -> LoginResult:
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
            if not is_cognito_sub(str(identity["sub"])):
                raise ValueError("not a Cognito sub")
        except (InvalidTokenError, ValueError) as exc:
            logger.warning("sign-in token rejected", extra={"reason": str(exc)})
            raise LoginFailedError("Sign-in could not be verified. Start again.") from None

        if pending.purpose == "link_google":
            return self._complete_google_link(
                pending, identity, tokens.refresh_token, session_cookie
            )

        email, email_verified = _display_email(identity)
        tenant_id = self._provision(str(identity["sub"]), email)
        session_id = _random_token()
        self._sessions.create(
            Session(
                session_hash=secret_hash(session_id),
                user_sub=str(identity["sub"]),
                username=str(identity.get("cognito:username") or identity["sub"]),
                email=email,
                email_verified=email_verified,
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

    # ------------------------------------------------------------------ Google linking

    def _complete_google_link(
        self,
        pending: PendingLogin,
        identity: dict[str, object],
        new_refresh_token: str,
        session_cookie: str | None,
    ) -> LoginResult:
        # This Google sign-in only proves who owns the Google account; it never becomes a
        # session. Its refresh token is revoked whatever happens next.
        try:
            self._oauth.revoke(new_refresh_token)
        except IdentityProviderError as exc:
            logger.warning("revoking the link sign-in failed", extra={"reason": str(exc)})

        if not session_cookie or secret_hash(session_cookie) != pending.link_session_hash:
            raise LinkRefusedError("Linking must finish in the browser that started it.")
        account = self.authenticate(session_cookie)
        directory = self._require_directory()

        google = [i for i in parse_identities(identity.get("identities")) if i.provider == GOOGLE]
        if len(google) != 1:
            raise LinkRefusedError("Google did not confirm an account. Try again.")
        google_id = google[0].user_id
        new_sub, new_username = str(identity["sub"]), str(identity.get("cognito:username", ""))
        done = LoginResult(session_id=None, return_to=pending.return_to, max_age_seconds=0)

        if new_sub == account.user_sub:
            return done  # already linked to this account

        try:
            profile = directory.get_user(new_username)
        except (UserNotFoundError, DirectoryError) as exc:
            logger.warning("link: profile lookup failed", extra={"reason": str(exc)})
            raise LinkRefusedError("Linking failed. Try again.") from None
        created_by_this_sign_in = (
            profile.username.lower().startswith(_GOOGLE_PROFILE_PREFIX)
            and profile.status == "EXTERNAL_PROVIDER"
            and profile.sub == new_sub
            and profile.identities == (LinkedIdentity(GOOGLE, google_id),)
            and profile.created_at >= pending.started_at - _CREATION_SKEW
        )
        if not created_by_this_sign_in:
            logger.info(
                "link refused: Google account has its own profile",
                extra={"user_sub": account.user_sub, "other_sub": new_sub},
            )
            raise LinkRefusedError("This Google account is already used by another Cordin account.")
        try:
            directory.delete_user(profile.username)
            directory.link_provider(account.username, GOOGLE, google_id)
        except DirectoryError as exc:
            # If the delete worked and the link failed, the next Google sign-in creates a
            # fresh profile; the deleted one was minutes old and owned nothing.
            logger.warning("link failed", extra={"reason": str(exc), "user_sub": account.user_sub})
            raise LinkRefusedError("Linking failed. Try again.") from None
        logger.info("google linked", extra={"user_sub": account.user_sub})
        return done

    def linked_identities(self, session: Session) -> tuple[LinkedIdentity, ...]:
        return self._directory_user(session).identities

    def unlink_google(self, session: Session) -> None:
        if session.username.lower().startswith(_GOOGLE_PROFILE_PREFIX):
            # Disabling the provider on a Google-only profile disables the account itself.
            raise LinkRefusedError("Google is how this account signs in; it cannot be unlinked.")
        user = self._directory_user(session)
        google = [i for i in user.identities if i.provider == GOOGLE]
        if not google:
            raise NotLinkedError("Google is not linked to this account.")
        directory = self._require_directory()
        try:
            for linked in google:
                directory.unlink_provider(GOOGLE, linked.user_id)
            # R2c F20: unlinking alone keeps the copied Google email on the profile.
            directory.delete_attributes(user.username, [GOOGLE_EMAIL])
        except DirectoryError as exc:
            logger.warning("unlink failed", extra={"reason": str(exc)})
            raise AuthUnavailableError("Unlinking failed. Try again.") from None
        logger.info("google unlinked", extra={"user_sub": session.user_sub})

    def _require_directory(self) -> UserDirectory:
        if self._directory is None:
            raise ProviderDisabledError("Account linking is not available.")
        return self._directory

    def _directory_user(self, session: Session) -> DirectoryUser:
        try:
            return self._require_directory().get_user(session.username)
        except UserNotFoundError:
            self._sessions.delete(session.session_hash)
            raise SessionEndedError("Your account no longer exists.") from None
        except DirectoryError as exc:
            logger.warning("profile lookup failed", extra={"reason": str(exc)})
            raise AuthUnavailableError("Try again shortly.") from None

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

    def workspace_access_token(self, session: Session, workspace_id: str) -> str:
        """An access token whose `cordin_workspace` claim names the workspace, which
        a harness with per-user tools requires (ADR-0016). Refreshes if the stored
        token was issued for another one."""
        now = self._clock()
        fresh = session.access_expires_at - now > REFRESH_MARGIN
        if fresh and self._claimed_workspace(session.access_token) == workspace_id:
            return session.access_token
        token = self._refresh(session, now, workspace_id=workspace_id).access_token
        if self._claimed_workspace(token) != workspace_id:
            # The pool's pre token generation trigger did not add it.
            logger.error("refreshed token lacks the workspace claim")
            raise AuthUnavailableError("Sign-in could not be verified.")
        return token

    def _claimed_workspace(self, access_token: str) -> str | None:
        try:
            claim = self._verifier.verify_access_token(access_token).get(WORKSPACE_CLAIM)
        except InvalidTokenError:
            return None
        return str(claim) if claim is not None else None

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

    def _refresh(
        self, session: Session, now: datetime, *, workspace_id: str | None = None
    ) -> Session:
        """With `workspace_id`, the new access token names that workspace, and the
        returned session holds it even if another request stored a different one."""
        try:
            tokens = (
                self._oauth.refresh(session.refresh_token)
                if workspace_id is None
                else self._oauth.refresh_for_workspace(session.refresh_token, workspace_id)
            )
        except IdentityProviderError as exc:
            if not exc.rejected:
                logger.warning("token refresh failed", extra={"reason": str(exc)})
                raise AuthUnavailableError("Sign-in is unavailable. Try again shortly.") from None
            # Another request may have rotated the token first; use its result if so.
            latest = self._sessions.get(session.session_hash)
            if latest is not None and latest.version != session.version:
                if (
                    workspace_id is None
                    or self._claimed_workspace(latest.access_token) == workspace_id
                ):
                    return latest
                return self._refresh(latest, now, workspace_id=workspace_id)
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
        if updated is not None:
            return updated
        latest = self._reload(session)
        if workspace_id is None:
            return latest
        return replace(latest, access_token=tokens.access_token)
