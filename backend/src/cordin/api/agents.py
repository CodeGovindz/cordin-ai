"""Agent drafts: create, read, list, replace, delete.

Concurrency uses HTTP's standard mechanism: every response carries an `ETag` (the
revision), and `PUT` requires `If-Match` with that ETag. A stale ETag returns 412
Precondition Failed; a missing one returns 428 Precondition Required.
"""

import re
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from pydantic import BaseModel

from cordin.api.deps import Agents
from cordin.api.security import AgentReader, AgentWriter, WorkspaceAccess, header_workspace
from cordin.core.errors import AppError, ErrorResponse, PreconditionRequiredError
from cordin.domain.agents import AGENT_ID_PATTERN, Agent, AgentLimits, AgentSpec, ToolRef
from cordin.domain.builtins import BuiltinTool
from cordin.domain.models import ModelRef
from cordin.domain.workspaces import Permission
from cordin.services.publishing import PublishingService
from cordin.services.tools import ToolPinner

router = APIRouter(prefix="/v1/agents", tags=["agents"])

_ETAG_RE: Final = re.compile(r'^"(\d{1,18})"$')

AgentId = Annotated[str, Path(pattern=AGENT_ID_PATTERN)]


class AgentResponse(BaseModel):
    id: str
    name: str
    description: str
    instructions: str
    model: ModelRef
    limits: AgentLimits
    tools: list[ToolRef]
    # Always shown: an update replaces the whole spec, so a setting left out here would be
    # lost by a client that reads an agent and saves it back.
    builtin_tools: list[BuiltinTool] = []
    memory: bool = False
    record_runs: bool = False
    revision: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, agent: Agent) -> "AgentResponse":
        return cls(
            id=agent.id,
            **agent.spec.model_dump(),
            revision=agent.revision,
            created_at=agent.created_at,
            updated_at=agent.updated_at,
        )


class AgentListResponse(BaseModel):
    items: list[AgentResponse]
    next_cursor: str | None


class InvalidETagError(AppError):
    code = "invalid_etag"


def _etag(agent: Agent) -> str:
    return f'"{agent.revision}"'


def expected_revision(if_match: str | None) -> int:
    if if_match is None:
        raise PreconditionRequiredError("Send If-Match with the agent's current ETag to update it.")
    match = _ETAG_RE.fullmatch(if_match.strip())
    if match is None:
        raise InvalidETagError('If-Match must be the ETag returned by the API, e.g. "3".')
    return int(match.group(1))


_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
}


def _check_tools(request: Request, tenant: str, spec: AgentSpec) -> None:
    """Report a connector or operation that does not exist when the draft is saved;
    the revisions are pinned only when a version is created."""
    if spec.tools:
        pinner: ToolPinner = request.app.state.tool_pinner
        pinner.pin(tenant, spec.tools)


@router.post("", status_code=HTTPStatus.CREATED, responses=_errors)
def create_agent(
    spec: AgentSpec, tenant: AgentWriter, agents: Agents, request: Request, response: Response
) -> AgentResponse:
    _check_tools(request, tenant, spec)
    agent = agents.create(tenant, spec)
    response.headers["ETag"] = _etag(agent)
    response.headers["Location"] = f"/v1/agents/{agent.id}"
    return AgentResponse.of(agent)


@router.get("", responses=_errors)
def list_agents(
    tenant: AgentReader,
    agents: Agents,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> AgentListResponse:
    page = agents.list(tenant, limit=limit, cursor=cursor)
    return AgentListResponse(
        items=[AgentResponse.of(a) for a in page.items], next_cursor=page.next_cursor
    )


@router.get("/{agent_id}", responses=_errors)
def get_agent(
    agent_id: AgentId, tenant: AgentReader, agents: Agents, response: Response
) -> AgentResponse:
    agent = agents.get(tenant, agent_id)
    response.headers["ETag"] = _etag(agent)
    return AgentResponse.of(agent)


@router.put(
    "/{agent_id}",
    responses={
        **_errors,
        412: {"model": ErrorResponse},
        428: {"model": ErrorResponse},
    },
)
def replace_agent(
    agent_id: AgentId,
    spec: AgentSpec,
    tenant: AgentWriter,
    agents: Agents,
    response: Response,
    request: Request,
    if_match: Annotated[str | None, Header(max_length=40)] = None,
) -> AgentResponse:
    _check_tools(request, tenant, spec)
    agent = agents.replace(tenant, agent_id, spec, expected_revision=expected_revision(if_match))
    response.headers["ETag"] = _etag(agent)
    return AgentResponse.of(agent)


@router.delete(
    "/{agent_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses={**_errors, 409: {"model": ErrorResponse}},
)
def delete_agent(
    agent_id: AgentId,
    access: Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_WRITE))],
    request: Request,
) -> None:
    """Deletes the draft and its versions and deployments. A published agent can be
    deleted only by an owner (ADR-0005); one with a deployment in progress cannot."""
    service: PublishingService = request.app.state.publishing
    service.delete_agent(
        access.workspace_id, agent_id, actor=access.session.user_sub, role=access.role
    )
