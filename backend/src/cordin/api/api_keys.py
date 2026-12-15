"""Workspace API keys (Task 7b), owners only.

    POST   /v1/workspaces/{ws}/api-keys            create; the full key is in this response only
    GET    /v1/workspaces/{ws}/api-keys            list (never the secret)
    DELETE /v1/workspaces/{ws}/api-keys/{key_id}   revoke

Use a key with `POST /v1/agents/{agent_id}/invoke` and `Authorization: Bearer <key>`.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cordin.api.security import WorkspaceAccess, path_workspace
from cordin.core.errors import AppError, ErrorResponse
from cordin.domain.agents import AGENT_ID_PATTERN, is_agent_id
from cordin.domain.api_keys import (
    DEFAULT_LIFETIME,
    KEY_ID_PATTERN,
    MAX_AGENTS_PER_KEY,
    MAX_LIFETIME_DAYS,
    ApiKey,
)
from cordin.domain.workspaces import Permission
from cordin.repositories.agents import AgentNotFoundError, AgentRepository
from cordin.repositories.api_keys import ApiKeyRepository

router = APIRouter(tags=["api keys"])

KeyManager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.API_KEY_MANAGE))]
KeyId = Annotated[str, Path(pattern=KEY_ID_PATTERN)]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (400, 401, 403, 404, 409)
}


class UnknownAgentError(AppError):
    code = "unknown_agent"


class KeyStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


class CreateKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    agent_ids: list[str] = Field(min_length=1, max_length=MAX_AGENTS_PER_KEY)
    expires_in_days: int = Field(default=DEFAULT_LIFETIME.days, ge=1, le=MAX_LIFETIME_DAYS)

    @field_validator("name")
    @classmethod
    def _printable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("must not contain control characters")
        return value

    @field_validator("agent_ids")
    @classmethod
    def _agents(cls, value: list[str]) -> list[str]:
        if any(not is_agent_id(a) for a in value):
            raise ValueError(f"each agent ID must match {AGENT_ID_PATTERN}")
        if len(set(value)) != len(value):
            raise ValueError("agent IDs must be unique")
        return value


class KeyView(BaseModel):
    id: str
    name: str
    agent_ids: list[str]
    status: KeyStatus
    created_by: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None

    @classmethod
    def of(cls, key: ApiKey, now: datetime) -> "KeyView":
        if key.revoked_at is not None:
            status = KeyStatus.REVOKED
        elif now >= key.expires_at:
            status = KeyStatus.EXPIRED
        else:
            status = KeyStatus.ACTIVE
        return cls(
            id=key.id,
            name=key.name,
            agent_ids=sorted(key.agent_ids),
            status=status,
            created_by=key.created_by,
            created_at=key.created_at,
            expires_at=key.expires_at,
            revoked_at=key.revoked_at,
            revoked_by=key.revoked_by,
        )


class CreatedKey(KeyView):
    key: str = Field(description="The full key. It is shown only in this response.")


class KeyList(BaseModel):
    items: list[KeyView]


def _keys(request: Request) -> ApiKeyRepository:
    repo: ApiKeyRepository = request.app.state.api_keys
    return repo


def _now(request: Request) -> datetime:
    now: datetime = request.app.state.clock()
    return now


@router.post(
    "/v1/workspaces/{workspace_id}/api-keys", status_code=HTTPStatus.CREATED, responses=_errors
)
async def create_key(
    body: CreateKeyRequest, request: Request, access: KeyManager, response: Response
) -> CreatedKey:
    agents: AgentRepository = request.app.state.agent_repository

    def create() -> tuple[ApiKey, str]:
        for agent_id in body.agent_ids:
            try:
                agents.get(access.workspace_id, agent_id)
            except AgentNotFoundError:
                raise UnknownAgentError(f"No agent {agent_id} in this workspace.") from None
        return _keys(request).create(
            access.workspace_id,
            name=body.name,
            agent_ids=frozenset(body.agent_ids),
            lifetime=timedelta(days=body.expires_in_days),
            actor=access.session.user_sub,
        )

    key, full_key = await anyio.to_thread.run_sync(create)
    response.headers["Cache-Control"] = "no-store"
    return CreatedKey(**KeyView.of(key, _now(request)).model_dump(), key=full_key)


@router.get("/v1/workspaces/{workspace_id}/api-keys", responses=_errors)
async def list_keys(request: Request, access: KeyManager) -> KeyList:
    keys = await anyio.to_thread.run_sync(_keys(request).list, access.workspace_id)
    now = _now(request)
    return KeyList(items=[KeyView.of(k, now) for k in keys])


@router.delete(
    "/v1/workspaces/{workspace_id}/api-keys/{key_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
async def revoke_key(key_id: KeyId, request: Request, access: KeyManager) -> None:
    await anyio.to_thread.run_sync(
        lambda: _keys(request).revoke(access.workspace_id, key_id, actor=access.session.user_sub)
    )
