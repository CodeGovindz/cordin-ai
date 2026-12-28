"""Workspaces, members and invites (Task 5d).

    GET    /v1/workspaces                                    my workspaces and roles
    POST   /v1/workspaces                                    create one (I become owner)
    GET    /v1/workspaces/{ws}                               member+
    PUT    /v1/workspaces/{ws}/settings                      owner: require_approval
    GET    /v1/workspaces/{ws}/audit                         owner: audit log, newest first
    GET    /v1/workspaces/{ws}/members                       member+
    PATCH  /v1/workspaces/{ws}/members/{user_id}             owner: change a role
    DELETE /v1/workspaces/{ws}/members/{user_id}             owner, or the member leaving
    POST   /v1/workspaces/{ws}/invites                       owner
    GET    /v1/workspaces/{ws}/invites                       owner
    DELETE /v1/workspaces/{ws}/invites/{invite_id}           owner: revoke
    GET    /v1/me/invites                                    invites to my verified email
    POST   /v1/me/invites/{invite_id}/accept                 join

Invites are not emailed yet (no outbound email service in v1): the invitee sees them in
`GET /v1/me/invites` after signing in with the invited, verified address.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cordin.api.security import (
    CurrentSession,
    WorkspaceAccess,
    path_workspace,
    workspace_repository,
)
from cordin.core.errors import AppError, ErrorResponse, ForbiddenError
from cordin.domain.audit import AuditAction
from cordin.domain.workspaces import (
    INVITE_ID_PATTERN,
    Invite,
    Membership,
    Permission,
    Role,
    allows,
    normalize_email,
)
from cordin.repositories.audit import AuditRepository
from cordin.repositories.workspaces import InviteNotFoundError, WorkspaceNotFoundError
from cordin.services.publishing import PublishingService

router = APIRouter(tags=["workspaces"])

_USER_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
UserId = Annotated[str, Path(pattern=_USER_ID)]
InviteId = Annotated[str, Path(pattern=INVITE_ID_PATTERN)]

MemberReader = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.MEMBER_READ))]
MemberManager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.MEMBER_MANAGE))]
SettingsManager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.WORKSPACE_SETTINGS))]
AuditReader = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.AUDIT_READ))]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (400, 401, 403, 404, 409)
}


class EmailNotVerifiedError(AppError):
    status_code = HTTPStatus.FORBIDDEN
    code = "email_not_verified"


# ----------------------------------------------------------------- shapes


class WorkspaceName(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def _printable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("must not contain control characters")
        return value


class WorkspaceSummary(BaseModel):
    id: str
    name: str
    role: Role


class WorkspaceList(BaseModel):
    items: list[WorkspaceSummary]


class WorkspaceDetail(WorkspaceSummary):
    member_count: int
    created_at: datetime
    require_approval: bool = False


class SettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    require_approval: bool


class SettingsResponse(BaseModel):
    require_approval: bool


class AuditEntry(BaseModel):
    action: AuditAction
    actor: str
    target: str
    at: datetime
    details: dict[str, str | int | bool | None]


class AuditList(BaseModel):
    items: list[AuditEntry]
    next_cursor: str | None


class Member(BaseModel):
    user_id: str
    email: str | None
    role: Role
    joined_at: datetime

    @classmethod
    def of(cls, m: Membership) -> "Member":
        return cls(user_id=m.user_sub, email=m.email, role=m.role, joined_at=m.joined_at)


class MemberList(BaseModel):
    items: list[Member]


class RoleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    role: Role

    @field_validator("email")
    @classmethod
    def _address(cls, value: str) -> str:
        return normalize_email(value)  # ValueError -> 422


class InviteResponse(BaseModel):
    id: str
    workspace_id: str
    workspace_name: str
    email: str
    role: Role
    expires_at: datetime

    @classmethod
    def of(cls, i: Invite) -> "InviteResponse":
        return cls(
            id=i.id,
            workspace_id=i.workspace_id,
            workspace_name=i.workspace_name,
            email=i.email,
            role=i.role,
            expires_at=i.expires_at,
        )


class InviteList(BaseModel):
    items: list[InviteResponse]


# ----------------------------------------------------------------- workspaces


@router.get("/v1/workspaces", responses=_errors)
def list_workspaces(request: Request, session: CurrentSession) -> WorkspaceList:
    memberships = workspace_repository(request).for_user(session.user_sub)
    return WorkspaceList(
        items=[
            WorkspaceSummary(id=m.workspace_id, name=m.workspace_name, role=m.role)
            for m in memberships
        ]
    )


@router.post("/v1/workspaces", status_code=HTTPStatus.CREATED, responses=_errors)
def create_workspace(
    body: WorkspaceName, request: Request, session: CurrentSession, response: Response
) -> WorkspaceDetail:
    ws = workspace_repository(request).create(session.user_sub, session.email, body.name)
    response.headers["Location"] = f"/v1/workspaces/{ws.id}"
    return WorkspaceDetail(
        id=ws.id, name=ws.name, role=Role.OWNER, member_count=1, created_at=ws.created_at
    )


@router.get("/v1/workspaces/{workspace_id}", responses=_errors)
def get_workspace(request: Request, access: MemberReader) -> WorkspaceDetail:
    ws = workspace_repository(request).get(access.workspace_id)
    if ws is None:  # deleted between the membership check and now
        raise WorkspaceNotFoundError()
    return WorkspaceDetail(
        id=ws.id,
        name=ws.name,
        role=access.role,
        member_count=ws.member_count,
        created_at=ws.created_at,
        require_approval=ws.require_approval,
    )


@router.put("/v1/workspaces/{workspace_id}/settings", responses=_errors)
def change_settings(
    body: SettingsRequest, request: Request, access: SettingsManager
) -> SettingsResponse:
    """`require_approval` can be turned on only while the workspace has two owners
    (ADR-0005), so another owner can always approve."""
    ws = workspace_repository(request).set_require_approval(
        access.workspace_id, body.require_approval, actor=access.session.user_sub
    )
    return SettingsResponse(require_approval=ws.require_approval)


@router.get("/v1/workspaces/{workspace_id}/audit", responses=_errors)
def audit_log(
    request: Request,
    access: AuditReader,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> AuditList:
    repo: AuditRepository = request.app.state.audit
    page = repo.list(access.workspace_id, limit=limit, cursor=cursor)
    return AuditList(
        items=[
            AuditEntry(
                action=e.action, actor=e.actor, target=e.target, at=e.at, details=dict(e.details)
            )
            for e in page.items
        ],
        next_cursor=page.next_cursor,
    )


# ----------------------------------------------------------------- members


@router.get("/v1/workspaces/{workspace_id}/members", responses=_errors)
def list_members(request: Request, access: MemberReader) -> MemberList:
    members = workspace_repository(request).members(access.workspace_id)
    return MemberList(items=[Member.of(m) for m in members])


@router.patch("/v1/workspaces/{workspace_id}/members/{user_id}", responses=_errors)
def change_role(
    user_id: UserId, body: RoleChange, request: Request, access: MemberManager
) -> Member:
    return Member.of(
        workspace_repository(request).change_role(
            access.workspace_id, user_id, body.role, actor=access.session.user_sub
        )
    )


@router.delete(
    "/v1/workspaces/{workspace_id}/members/{user_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
def remove_member(user_id: UserId, request: Request, access: MemberReader) -> None:
    leaving = user_id == access.session.user_sub
    if not leaving and not allows(access.role, Permission.MEMBER_MANAGE):
        raise ForbiddenError(f"Your role ({access.role.value}) cannot remove members.")
    # What agents remember about them goes too, by a job written with the removal.
    publishing: PublishingService = request.app.state.publishing
    cleanup = (
        request.app.state.lifecycle.member_cleanup(access.workspace_id, user_id)
        if publishing.remembers
        else None
    )
    workspace_repository(request).remove(
        access.workspace_id,
        user_id,
        actor=access.session.user_sub,
        also=[cleanup[1]] if cleanup else [],
    )
    if cleanup:
        publishing.runner.submit(cleanup[0])


# ----------------------------------------------------------------- invites


@router.post(
    "/v1/workspaces/{workspace_id}/invites", status_code=HTTPStatus.CREATED, responses=_errors
)
def create_invite(body: InviteRequest, request: Request, access: MemberManager) -> InviteResponse:
    invite = workspace_repository(request).create_invite(
        access.workspace_id, body.email, body.role, access.session.user_sub
    )
    return InviteResponse.of(invite)


@router.get("/v1/workspaces/{workspace_id}/invites", responses=_errors)
def list_invites(request: Request, access: MemberManager) -> InviteList:
    invites = workspace_repository(request).invites(access.workspace_id)
    return InviteList(items=[InviteResponse.of(i) for i in invites])


@router.delete(
    "/v1/workspaces/{workspace_id}/invites/{invite_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
def revoke_invite(invite_id: InviteId, request: Request, access: MemberManager) -> None:
    workspace_repository(request).revoke_invite(
        access.workspace_id, invite_id, actor=access.session.user_sub
    )


@router.get("/v1/me/invites", responses=_errors)
def my_invites(request: Request, session: CurrentSession) -> InviteList:
    if not (session.email and session.email_verified):
        return InviteList(items=[])
    invites = workspace_repository(request).invites_for(session.email)
    return InviteList(items=[InviteResponse.of(i) for i in invites])


@router.post("/v1/me/invites/{invite_id}/accept", responses=_errors)
def accept_invite(
    invite_id: InviteId, request: Request, session: CurrentSession
) -> WorkspaceSummary:
    if not (session.email and session.email_verified):
        raise EmailNotVerifiedError("Invites can be accepted only with a verified email address.")
    repo = workspace_repository(request)
    invite = next((i for i in repo.invites_for(session.email) if i.id == invite_id), None)
    if invite is None:
        raise InviteNotFoundError()
    member = repo.accept_invite(invite.workspace_id, invite.id, session.user_sub, session.email)
    return WorkspaceSummary(id=member.workspace_id, name=member.workspace_name, role=member.role)
