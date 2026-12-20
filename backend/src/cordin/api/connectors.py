"""Workspace connectors (Task 10, ADR-0004a): HTTP APIs that agents call as tools.

    POST   /v1/workspaces/{ws}/connectors                     owner     create (schema + key)
    GET    /v1/workspaces/{ws}/connectors                     builder+  list
    GET    /v1/workspaces/{ws}/connectors/{id}                builder+  with its revisions
    POST   /v1/workspaces/{ws}/connectors/{id}/revisions      owner     new schema
    PUT    /v1/workspaces/{ws}/connectors/{id}/key            owner     new API key
    DELETE /v1/workspaces/{ws}/connectors/{id}                owner     refused while in use

The schema is an OpenAPI 3.0 or 3.1 JSON document, uploaded in the request (never
fetched). The API key is write-only: no response ever contains it.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from cordin.api.security import WorkspaceAccess, path_workspace
from cordin.core.errors import ErrorResponse
from cordin.domain.connectors import (
    CONNECTOR_ID_PATTERN,
    ApiKeyAuth,
    Connector,
    ConnectorRevision,
    ConnectorValidationError,
    CredentialLocation,
    RevisionStatus,
)
from cordin.domain.workspaces import Permission
from cordin.services.connectors import ConnectorService, InvalidConnectorError

router = APIRouter(tags=["connectors"])

Reader = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.CONNECTOR_READ))]
Manager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.CONNECTOR_MANAGE))]
ConnectorId = Annotated[str, Path(pattern=CONNECTOR_ID_PATTERN)]
Schema = Annotated[dict[str, Any], Field(description="An OpenAPI 3.0 or 3.1 document")]
ApiKey = Annotated[SecretStr, Field(min_length=1, max_length=4096)]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (400, 401, 403, 404, 409, 502, 503)
}


class AuthSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    location: CredentialLocation
    parameter_name: str = Field(min_length=1, max_length=64, examples=["X-API-Key"])
    prefix: str | None = Field(default=None, min_length=1, max_length=64, examples=["Bearer "])

    def to_domain(self) -> ApiKeyAuth:
        try:
            return ApiKeyAuth(self.location, self.parameter_name, self.prefix)
        except ConnectorValidationError as exc:
            raise InvalidConnectorError(str(exc)) from None


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("must not contain control characters")
    return value


class CreateConnectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    openapi: Schema
    auth: AuthSettings | None = Field(
        default=None, description="Where the API key goes. Omit for an API without a key."
    )
    api_key: ApiKey | None = None

    _name = field_validator("name", "description")(_printable)


class ReviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    openapi: Schema


class KeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: ApiKey


class OperationView(BaseModel):
    operation_id: str
    method: str
    path: str
    summary: str


class RevisionView(BaseModel):
    number: int
    status: RevisionStatus
    target_name: str
    server_url: str
    schema_sha256: str
    operations: list[OperationView]
    created_by: str
    created_at: datetime

    @classmethod
    def of(cls, r: ConnectorRevision) -> "RevisionView":
        return cls(
            number=r.number,
            status=r.status,
            target_name=r.target_name,
            server_url=r.server_url,
            schema_sha256=r.schema_sha256,
            operations=[
                OperationView(
                    operation_id=o.operation_id, method=o.method, path=o.path, summary=o.summary
                )
                for o in r.operations
            ],
            created_by=r.created_by,
            created_at=r.created_at,
        )


class ConnectorView(BaseModel):
    id: str
    name: str
    description: str
    auth: AuthSettings | None
    has_key: bool
    current_revision: int = Field(description="The revision new versions pin; 0 if none is ready")
    deleting: bool
    created_by: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, c: Connector) -> "ConnectorView":
        auth = (
            None
            if c.auth is None
            else AuthSettings(
                location=c.auth.location, parameter_name=c.auth.parameter_name, prefix=c.auth.prefix
            )
        )
        return cls(
            id=c.id,
            name=c.name,
            description=c.description,
            auth=auth,
            has_key=c.credential_provider_arn is not None,
            current_revision=c.current_revision,
            deleting=c.deleting,
            created_by=c.created_by,
            created_at=c.created_at,
            updated_at=c.updated_at,
        )


class ConnectorDetail(ConnectorView):
    revisions: list[RevisionView]


class ConnectorList(BaseModel):
    items: list[ConnectorView]


def _service(request: Request) -> ConnectorService:
    service: ConnectorService = request.app.state.connectors
    return service


def _newest_first(revision: ConnectorRevision) -> int:
    return -revision.number


async def _detail(request: Request, tenant_id: str, connector_id: str) -> ConnectorDetail:
    service = _service(request)
    connector = await anyio.to_thread.run_sync(service.get, tenant_id, connector_id)
    revisions = await anyio.to_thread.run_sync(service.revisions, tenant_id, connector_id)
    return ConnectorDetail(
        **ConnectorView.of(connector).model_dump(),
        revisions=[RevisionView.of(r) for r in sorted(revisions, key=_newest_first)],
    )


@router.post(
    "/v1/workspaces/{workspace_id}/connectors",
    status_code=HTTPStatus.CREATED,
    responses=_errors,
)
async def create_connector(
    body: CreateConnectorRequest, request: Request, access: Manager, response: Response
) -> ConnectorDetail:
    auth = body.auth.to_domain() if body.auth is not None else None
    connector = await anyio.to_thread.run_sync(
        lambda: _service(request).create(
            access.workspace_id,
            name=body.name,
            description=body.description,
            document=body.openapi,
            auth=auth,
            api_key=body.api_key.get_secret_value() if body.api_key is not None else None,
            actor=access.session.user_sub,
        )
    )
    response.headers["Location"] = f"/v1/workspaces/{access.workspace_id}/connectors/{connector.id}"
    return await _detail(request, access.workspace_id, connector.id)


@router.get("/v1/workspaces/{workspace_id}/connectors", responses=_errors)
async def list_connectors(request: Request, access: Reader) -> ConnectorList:
    items = await anyio.to_thread.run_sync(_service(request).connectors, access.workspace_id)
    return ConnectorList(items=[ConnectorView.of(c) for c in items])


@router.get("/v1/workspaces/{workspace_id}/connectors/{connector_id}", responses=_errors)
async def get_connector(
    connector_id: ConnectorId, request: Request, access: Reader
) -> ConnectorDetail:
    return await _detail(request, access.workspace_id, connector_id)


@router.post(
    "/v1/workspaces/{workspace_id}/connectors/{connector_id}/revisions",
    status_code=HTTPStatus.CREATED,
    responses=_errors,
)
async def revise_connector(
    connector_id: ConnectorId, body: ReviseRequest, request: Request, access: Manager
) -> ConnectorDetail:
    await anyio.to_thread.run_sync(
        lambda: _service(request).revise(
            access.workspace_id, connector_id, body.openapi, actor=access.session.user_sub
        )
    )
    return await _detail(request, access.workspace_id, connector_id)


@router.put("/v1/workspaces/{workspace_id}/connectors/{connector_id}/key", responses=_errors)
async def set_connector_key(
    connector_id: ConnectorId, body: KeyRequest, request: Request, access: Manager
) -> ConnectorView:
    connector = await anyio.to_thread.run_sync(
        lambda: _service(request).set_key(
            access.workspace_id,
            connector_id,
            body.api_key.get_secret_value(),
            actor=access.session.user_sub,
        )
    )
    return ConnectorView.of(connector)


@router.delete(
    "/v1/workspaces/{workspace_id}/connectors/{connector_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
async def delete_connector(connector_id: ConnectorId, request: Request, access: Manager) -> None:
    await anyio.to_thread.run_sync(
        lambda: _service(request).delete(
            access.workspace_id, connector_id, actor=access.session.user_sub
        )
    )
