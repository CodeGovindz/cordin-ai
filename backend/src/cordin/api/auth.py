"""Sign-in routes for browsers (backend-for-frontend), and `GET /v1/me`.

    GET    /auth/login?return_to=/path[&provider=google] -> 302 to Cognito (or Google)
    GET    /auth/callback?code&state     -> session cookie, 303 to return_to
    POST   /auth/logout                  -> session deleted, refresh token revoked
    GET    /v1/me                        -> who is signed in, and the CSRF token
    GET    /v1/me/identities             -> sign-in methods linked to this account
    POST   /v1/me/identities/google      -> URL that starts linking Google (navigate to it)
    DELETE /v1/me/identities/google      -> unlink Google

No Cognito token ever reaches the browser.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from cordin.api.security import LOGIN_COOKIE, SESSION_COOKIE, CurrentSession, auth_service
from cordin.core.errors import ErrorResponse
from cordin.services.auth import LOGIN_TTL, LoginFailedError, safe_return_to

router = APIRouter(tags=["auth"])

_NO_STORE = {"Cache-Control": "no-store"}
# The pre sign-up trigger's refusal (infra/lambda/pre_signup). A test keeps them equal.
NOT_INVITED = "Sign-up is by invitation only."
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


class HomeResponse(BaseModel):
    service: str
    sign_in: str
    me: str


@router.get("/", include_in_schema=False)
def home() -> HomeResponse:
    """Where Cognito sends the browser after sign-out (AuthStack logout URL). Replaced by
    the frontend later; until then it says where to go next."""
    return HomeResponse(service="cordin-api", sign_in="/auth/login", me="/v1/me")


@router.get("/auth/login", status_code=HTTPStatus.FOUND, responses=_errors)
def login(
    request: Request,
    return_to: Annotated[str | None, Query(max_length=512)] = None,
    provider: Annotated[Literal["google"] | None, Query()] = None,
) -> RedirectResponse:
    start = auth_service(request).begin_login(return_to, provider=provider)
    response = RedirectResponse(start.redirect_url, status_code=HTTPStatus.FOUND, headers=_NO_STORE)
    _set_cookie(response, LOGIN_COOKIE, start.state, int(LOGIN_TTL.total_seconds()))
    return response


def _sign_in_failed(page: str, failure: LoginFailedError) -> RedirectResponse:
    """Back to the app's sign-in page. Only one of two fixed words goes in the address."""
    reason = "not_invited" if NOT_INVITED in failure.message else "failed"
    response = RedirectResponse(
        f"{page}?error={reason}", status_code=HTTPStatus.SEE_OTHER, headers=_NO_STORE
    )
    _clear_cookie(response, LOGIN_COOKIE)
    return response


@router.get("/auth/callback", status_code=HTTPStatus.SEE_OTHER, responses=_errors)
def callback(
    request: Request,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    state: Annotated[str | None, Query(max_length=64)] = None,
    error: Annotated[str | None, Query(max_length=128)] = None,
    error_description: Annotated[str | None, Query(max_length=2048)] = None,
    login_state: Annotated[str | None, Cookie(alias=LOGIN_COOKIE, max_length=64)] = None,
    session_id: Annotated[str | None, Cookie(alias=SESSION_COOKIE, max_length=64)] = None,
) -> RedirectResponse:
    try:
        return _finish_sign_in(
            request, code, state, error, error_description, login_state, session_id
        )
    except LoginFailedError as failure:
        page: str | None = request.app.state.settings.sign_in_page_url
        if page is None:
            raise
        return _sign_in_failed(page, failure)


def _finish_sign_in(
    request: Request,
    code: str | None,
    state: str | None,
    error: str | None,
    error_description: str | None,
    login_state: str | None,
    session_id: str | None,
) -> RedirectResponse:
    if error is not None or not code or not state:
        # The sign-up trigger's own words, passed on by Cognito (Task 15b F129). Only
        # matched: the text in a URL is never repeated back.
        if error_description is not None and NOT_INVITED in error_description:
            raise LoginFailedError(f"{NOT_INVITED} Ask the owner to invite you.")
        raise LoginFailedError("Sign-in was cancelled or failed. Start again.")
    result = auth_service(request).complete_login(
        state=state, state_cookie=login_state, code=code, session_cookie=session_id
    )
    response = RedirectResponse(
        result.return_to, status_code=HTTPStatus.SEE_OTHER, headers=_NO_STORE
    )
    _clear_cookie(response, LOGIN_COOKIE)
    if result.session_id is not None:  # None: Google was linked to the current session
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
    default_workspace_id: str
    session: MeSession


@router.get("/v1/me", responses=_errors)
def me(session: CurrentSession, response: Response) -> MeResponse:
    response.headers.update(_NO_STORE)
    return MeResponse(
        user=MeUser(id=session.user_sub, email=session.email),
        default_workspace_id=session.tenant_id,
        session=MeSession(expires_at=session.expires_at, csrf_token=session.csrf_token),
    )


class IdentitiesResponse(BaseModel):
    password: bool
    google: bool


@router.get("/v1/me/identities", responses=_errors)
def identities(request: Request, session: CurrentSession, response: Response) -> IdentitiesResponse:
    linked = auth_service(request).linked_identities(session)
    response.headers.update(_NO_STORE)
    return IdentitiesResponse(
        password=not session.username.lower().startswith("google_"),
        google=session.username.lower().startswith("google_")
        or any(i.provider == "Google" for i in linked),
    )


class LinkStartResponse(BaseModel):
    # Navigate the browser here; it comes back through /auth/callback.
    redirect_url: str


@router.post("/v1/me/identities/google", responses={**_errors, 409: {"model": ErrorResponse}})
def link_google(
    request: Request,
    session: CurrentSession,
    response: Response,
    return_to: Annotated[str | None, Query(max_length=512)] = None,
) -> LinkStartResponse:
    start = auth_service(request).begin_google_link(session, safe_return_to(return_to))
    _set_cookie(response, LOGIN_COOKIE, start.state, int(LOGIN_TTL.total_seconds()))
    response.headers.update(_NO_STORE)
    return LinkStartResponse(redirect_url=start.redirect_url)


@router.delete(
    "/v1/me/identities/google",
    status_code=HTTPStatus.NO_CONTENT,
    responses={**_errors, 404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def unlink_google(request: Request, session: CurrentSession) -> None:
    auth_service(request).unlink_google(session)
