"""Who is calling, and what they may do (ADR-0003; Task 5d).

Browsers authenticate with the `__Host-cordin_session` cookie: Secure, HttpOnly,
SameSite=Lax, path `/`, no Domain. Requests that change state must also send the
session's CSRF token in `X-CSRF-Token` (the token comes from `GET /v1/me`).

Every tenant-owned route names the permission it needs. The workspace is the one in the
`X-Workspace-Id` header, or the user's default workspace without it (workspace routes
take it from the path instead). The caller's membership is read on every request, so a
removal or role change applies to the very next request. A workspace the caller does not
belong to is reported as not found, which does not reveal that it exists.
"""

from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Final

from fastapi import Cookie, Depends, Header, Path, Request

from cordin.core.errors import AppError, ForbiddenError, UnauthenticatedError
from cordin.domain.api_keys import ApiKey
from cordin.domain.workspaces import (
    DEFAULT_WORKSPACE_NAME,
    WORKSPACE_ID_PATTERN,
    Permission,
    Role,
    allows,
)
from cordin.repositories.api_keys import ApiKeyRepository, InvalidApiKeyError
from cordin.repositories.sessions import Session
from cordin.repositories.workspaces import WorkspaceNotFoundError, WorkspaceRepository
from cordin.services.auth import AuthService

SESSION_COOKIE: Final = "__Host-cordin_session"
LOGIN_COOKIE: Final = "__Host-cordin_login"
CSRF_HEADER: Final = "X-CSRF-Token"
WORKSPACE_HEADER: Final = "X-Workspace-Id"
_SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})


class CsrfError(AppError):
    status_code = HTTPStatus.FORBIDDEN
    code = "csrf_failed"


class WorkspaceRequiredError(AppError):
    code = "workspace_required"

    def __init__(self) -> None:
        super().__init__(f"You are no longer in your default workspace. Send {WORKSPACE_HEADER}.")


def auth_service(request: Request) -> AuthService:
    service: AuthService | None = request.app.state.auth
    if service is None:
        raise UnauthenticatedError("Authentication is not configured.")
    return service


def workspace_repository(request: Request) -> WorkspaceRepository:
    repo: WorkspaceRepository = request.app.state.workspaces
    return repo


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


@dataclass(frozen=True, slots=True)
class WorkspaceAccess:
    session: Session
    workspace_id: str
    role: Role


def _access(
    repo: WorkspaceRepository, session: Session, workspace_id: str | None
) -> WorkspaceAccess:
    if workspace_id is not None:
        member = repo.membership(workspace_id, session.user_sub)
        if member is None:
            raise WorkspaceNotFoundError()
        return WorkspaceAccess(session, workspace_id, member.role)
    member = repo.membership(session.tenant_id, session.user_sub)
    if member is None:
        # A session from before workspaces existed, or the user left their default.
        default = repo.ensure_default(session.user_sub, session.email, DEFAULT_WORKSPACE_NAME)
        member = repo.membership(default, session.user_sub)
        if member is None:
            raise WorkspaceRequiredError()
    return WorkspaceAccess(session, member.workspace_id, member.role)


def _check(access: WorkspaceAccess, permission: Permission) -> WorkspaceAccess:
    if not allows(access.role, permission):
        raise ForbiddenError(f"Your role ({access.role.value}) cannot do this.")
    return access


def header_workspace(permission: Permission) -> Callable[..., WorkspaceAccess]:
    """For tenant-owned routes such as /v1/agents: workspace from the header."""

    def dependency(
        request: Request,
        session: CurrentSession,
        workspace_id: Annotated[
            str | None, Header(alias=WORKSPACE_HEADER, pattern=WORKSPACE_ID_PATTERN)
        ] = None,
    ) -> WorkspaceAccess:
        return _check(_access(workspace_repository(request), session, workspace_id), permission)

    return dependency


def path_workspace(permission: Permission) -> Callable[..., WorkspaceAccess]:
    """For /v1/workspaces/{workspace_id}/...: workspace from the path."""

    def dependency(
        request: Request,
        session: CurrentSession,
        workspace_id: Annotated[str, Path(pattern=WORKSPACE_ID_PATTERN)],
    ) -> WorkspaceAccess:
        return _check(_access(workspace_repository(request), session, workspace_id), permission)

    return dependency


def _tenant(permission: Permission) -> Callable[..., str]:
    check = header_workspace(permission)

    def dependency(access: Annotated[WorkspaceAccess, Depends(check)]) -> str:
        return access.workspace_id

    return dependency


# The tenant (workspace ID) for a route, after the permission check.
AgentReader = Annotated[str, Depends(_tenant(Permission.AGENT_READ))]
AgentWriter = Annotated[str, Depends(_tenant(Permission.AGENT_WRITE))]
RunReader = Annotated[str, Depends(_tenant(Permission.RUN_READ))]
# Runs are charged to the user who starts them as well as the workspace (ADR-0006).
AgentTester = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_TEST))]
# Who is asking and in what role, for what one may read of a run (ADR-0018).
RunViewer = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.RUN_READ))]


# ---------------------------------------------------------------------- invoke (Task 7b)


class AmbiguousCredentialsError(AppError):
    code = "ambiguous_credentials"

    def __init__(self) -> None:
        super().__init__("Send either an API key or a session cookie, not both.")


@dataclass(frozen=True, slots=True)
class Invoker:
    """Who is invoking a published agent: a signed-in member, or an API key."""

    workspace_id: str
    principal: str  # Cognito sub, or `apikey:<key_id>`
    api_key: ApiKey | None
    session: Session | None  # set for members: their token is refreshed for harness runs


def _invoker(
    request: Request,
    authorization: Annotated[str | None, Header(max_length=200)] = None,
    session_id: Annotated[str | None, Cookie(alias=SESSION_COOKIE, max_length=64)] = None,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER, max_length=64)] = None,
    workspace_id: Annotated[
        str | None, Header(alias=WORKSPACE_HEADER, pattern=WORKSPACE_ID_PATTERN)
    ] = None,
) -> Invoker:
    """An API key (`Authorization: Bearer ck_...`) names its own workspace and needs no
    CSRF token: browsers never attach it to cross-site requests by themselves."""
    if authorization is None:
        session = _current_session(request, session_id, csrf_token)
        access = _check(
            _access(workspace_repository(request), session, workspace_id),
            Permission.AGENT_INVOKE,
        )
        return Invoker(access.workspace_id, session.user_sub, None, session)
    if session_id is not None:
        raise AmbiguousCredentialsError()
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise InvalidApiKeyError()
    keys: ApiKeyRepository = request.app.state.api_keys
    key = keys.authenticate(value.strip())
    if workspace_id is not None and workspace_id != key.tenant_id:
        raise WorkspaceNotFoundError()
    return Invoker(key.tenant_id, key.principal, key, None)


AgentInvoker = Annotated[Invoker, Depends(_invoker)]
