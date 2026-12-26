"""Workspaces (tenants), members and invites (Task 5d, ADR-0003 decision 9).

A workspace is the tenant: every agent, run and later resource belongs to exactly one.
People belong to workspaces through memberships keyed by their Cognito `sub`, never by
email. Email is used only to address an invite, and an invite is accepted only by a
signed-in user whose verified email matches it.
"""

import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

WORKSPACE_ID_PATTERN: Final = r"^ws-[0-9a-f]{24}$"
INVITE_ID_PATTERN: Final = r"^inv_[0-9a-f]{32}$"
MAX_MEMBERS: Final = 50
MAX_WORKSPACES_PER_USER: Final = 20
DEFAULT_WORKSPACE_NAME: Final = "My workspace"  # no personal data in workspace names
_EMAIL_RE: Final = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,63}$")


def new_workspace_id() -> str:
    return f"ws-{secrets.token_hex(12)}"


def new_invite_id() -> str:
    return f"inv_{secrets.token_hex(16)}"


def normalize_email(value: str) -> str:
    """Lower-case and trimmed. Raises ValueError for anything that is not an address."""
    email = value.strip().lower()
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("not an email address")
    return email


class Role(StrEnum):
    OWNER = "owner"  # members, invites, roles, plus everything a builder does
    BUILDER = "builder"  # create, edit, test and (later) publish agents
    VIEWER = "viewer"  # read agents and runs; (later) chat with published agents


class Permission(StrEnum):
    AGENT_READ = "agent:read"
    AGENT_WRITE = "agent:write"
    AGENT_TEST = "agent:test"
    RUN_READ = "run:read"
    MEMBER_READ = "member:read"
    MEMBER_MANAGE = "member:manage"
    USAGE_READ = "usage:read"
    WORKSPACE_SETTINGS = "workspace:settings"  # budget, require_approval
    AGENT_PUBLISH = "agent:publish"  # create versions, start deployments (ADR-0005)
    AGENT_APPROVE = "agent:approve"
    AGENT_ROLLBACK = "agent:rollback"
    AGENT_DELETE_PUBLISHED = "agent:delete_published"  # owner's choice, 2026-12-15
    AUDIT_READ = "audit:read"
    AGENT_INVOKE = "agent:invoke"  # run the live deployment; every role (owner's choice)
    API_KEY_MANAGE = "apikey:manage"
    CONNECTOR_READ = "connector:read"  # see connectors and attach them to agents
    CONNECTOR_MANAGE = "connector:manage"  # create, revise, change keys, delete
    DOCUMENT_WRITE = "document:write"  # upload and delete knowledge documents


_VIEWER: Final = frozenset(
    {
        Permission.AGENT_READ,
        Permission.RUN_READ,
        Permission.MEMBER_READ,
        Permission.USAGE_READ,
        Permission.AGENT_INVOKE,
    }
)
_BUILDER: Final = _VIEWER | {
    Permission.AGENT_WRITE,
    Permission.AGENT_TEST,
    Permission.AGENT_PUBLISH,
    Permission.AGENT_ROLLBACK,
    Permission.CONNECTOR_READ,
    Permission.DOCUMENT_WRITE,
}
ROLE_PERMISSIONS: Final[dict[Role, frozenset[Permission]]] = {
    Role.VIEWER: _VIEWER,
    Role.BUILDER: _BUILDER,
    Role.OWNER: _BUILDER
    | {
        Permission.MEMBER_MANAGE,
        Permission.WORKSPACE_SETTINGS,
        Permission.AGENT_APPROVE,
        Permission.AGENT_DELETE_PUBLISHED,
        Permission.AUDIT_READ,
        Permission.API_KEY_MANAGE,
        Permission.CONNECTOR_MANAGE,
    },
}


def allows(role: Role, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS[role]


@dataclass(frozen=True, slots=True)
class Workspace:
    id: str
    name: str
    created_by: str
    created_at: datetime
    member_count: int
    owner_count: int
    # ADR-0005: publishing needs approval by an owner other than the publisher.
    require_approval: bool = False


@dataclass(frozen=True, slots=True)
class Membership:
    workspace_id: str
    workspace_name: str
    user_sub: str
    email: str | None
    role: Role
    joined_at: datetime


@dataclass(frozen=True, slots=True)
class Invite:
    id: str
    workspace_id: str
    workspace_name: str
    email: str
    role: Role
    invited_by: str
    created_at: datetime
    expires_at: datetime
