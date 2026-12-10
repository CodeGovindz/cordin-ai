"""Sign-in routes for browsers (backend-for-frontend), and `GET /v1/me`.

    GET  /auth/login?return_to=/path   -> 302 to Cognito's sign-in page
    GET  /auth/callback?code&state     -> session cookie, 303 to return_to
    POST /auth/logout                  -> session deleted, refresh token revoked
    GET  /v1/me                        -> who is signed in, and the CSRF token

No Cognito token ever reaches the browser.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from cordin.api.security import LOGIN_COOKIE, SESSION_COOKIE, CurrentSession, auth_service
from cordin.core.errors import ErrorResponse
from cordin.services.auth import LOGIN_TTL, LoginFailedError

router = APIRouter(tags=["auth"])

_NO_STORE = {"Cache-Control": "no-store"}
_errors: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    # __Host- prefix: browsers accept it only with Secure, Path=/ and no Domain.
    # Browsers treat http://localhost as secure, so local development works too.
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax"
    )


def _clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


@router.get("/auth/login", status_code=HTTPStatus.FOUND, responses=_errors)
def login(
    request: Request,
    return_to: Annotated[str | None, Query(max_length=512)] = None,
) -> RedirectResponse:
    start = auth_service(request).begin_login(return_to)
    response = RedirectResponse(start.redirect_url, status_code=HTTPStatus.FOUND, headers=_NO_STORE)
    _set_cookie(response, LOGIN_COOKIE, start.state, int(LOGIN_TTL.total_seconds()))
    return response


@router.get("/auth/callback", status_code=HTTPStatus.SEE_OTHER, responses=_errors)
def callback(
    request: Request,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    state: Annotated[str | None, Query(max_length=64)] = None,
    error: Annotated[str | None, Query(max_length=128)] = None,
    login_state: Annotated[str | None, Cookie(alias=LOGIN_COOKIE, max_length=64)] = None,
) -> RedirectResponse:
    if error is not None or not code or not state:
        raise LoginFailedError("Sign-in was cancelled or failed. Start again.")
    result = auth_service(request).complete_login(state=state, state_cookie=login_state, code=code)
    response = RedirectResponse(
        result.return_to, status_code=HTTPStatus.SEE_OTHER, headers=_NO_STORE
    )
    _clear_cookie(response, LOGIN_COOKIE)
    _set_cookie(response, SESSION_COOKIE, result.session_id, result.max_age_seconds)
    return response


class LogoutResponse(BaseModel):
    # Opening this URL ends Cognito's own sign-in session as well.
    logout_url: str


@router.post("/auth/logout", responses=_errors)
def logout(request: Request, session: CurrentSession, response: Response) -> LogoutResponse:
    url = auth_service(request).logout(session)
    _clear_cookie(response, SESSION_COOKIE)
    response.headers.update(_NO_STORE)
    return LogoutResponse(logout_url=url)


class MeUser(BaseModel):
    id: str
    email: str | None


class MeSession(BaseModel):
    expires_at: datetime
    csrf_token: str


class MeResponse(BaseModel):
    user: MeUser
    tenant_id: str
    session: MeSession


@router.get("/v1/me", responses=_errors)
def me(session: CurrentSession, response: Response) -> MeResponse:
    response.headers.update(_NO_STORE)
    return MeResponse(
        user=MeUser(id=session.user_sub, email=session.email),
        tenant_id=session.tenant_id,
        session=MeSession(expires_at=session.expires_at, csrf_token=session.csrf_token),
    )
