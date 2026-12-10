"""Who is calling: the signed-in session behind the request (ADR-0003).

Browsers authenticate with the `__Host-cordin_session` cookie: Secure, HttpOnly,
SameSite=Lax, path `/`, no Domain. Requests that change state must also send the
session's CSRF token in `X-CSRF-Token` (the token comes from `GET /v1/me`).
"""

from http import HTTPStatus
from typing import Annotated, Final

from fastapi import Cookie, Depends, Header, Request

from cordin.core.errors import AppError, UnauthenticatedError
from cordin.repositories.sessions import Session
from cordin.services.auth import AuthService

SESSION_COOKIE: Final = "__Host-cordin_session"
LOGIN_COOKIE: Final = "__Host-cordin_login"
CSRF_HEADER: Final = "X-CSRF-Token"
_SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})


class CsrfError(AppError):
    status_code = HTTPStatus.FORBIDDEN
    code = "csrf_failed"


def auth_service(request: Request) -> AuthService:
    service: AuthService | None = request.app.state.auth
    if service is None:
        raise UnauthenticatedError("Authentication is not configured.")
    return service


def _current_session(
    request: Request,
    session_id: Annotated[str | None, Cookie(alias=SESSION_COOKIE, max_length=64)] = None,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER, max_length=64)] = None,
) -> Session:
    service = auth_service(request)
    if session_id is None:
        raise UnauthenticatedError("Sign in to continue.")
    session = service.authenticate(session_id)
    if request.method not in _SAFE_METHODS and not service.csrf_matches(session, csrf_token):
        raise CsrfError(f"Send the {CSRF_HEADER} header from GET /v1/me with this request.")
    return session


CurrentSession = Annotated[Session, Depends(_current_session)]


def _current_tenant(session: CurrentSession) -> str:
    return session.tenant_id


CurrentTenant = Annotated[str, Depends(_current_tenant)]
