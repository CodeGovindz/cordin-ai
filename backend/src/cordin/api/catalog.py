"""Catalog connectors in a workspace (Task 10b, ADR-0004b): APIs that act as each member
with their own account, such as GitHub.

    GET    /v1/workspaces/{ws}/catalog          builder+  the catalog, what is on, portal URL
    PUT    /v1/workspaces/{ws}/catalog/{id}     owner     turn on
    DELETE /v1/workspaces/{ws}/catalog/{id}     owner     turn off; refused while in use

Members connect their own accounts on the Consent Portal (`portal_url`), ahead of a chat
or from the `consent_required` event a run emits when they have not.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel

from cordin.api.security import WorkspaceAccess, path_workspace
from cordin.core.errors import ErrorResponse
from cordin.domain.catalog import CATALOG_ID_PATTERN
from cordin.domain.workspaces import Permission
from cordin.services.catalog import CatalogEntry, CatalogService

router = APIRouter(tags=["catalog"])

Reader = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.CONNECTOR_READ))]
Manager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.CONNECTOR_MANAGE))]
CatalogId = Annotated[str, Path(pattern=CATALOG_ID_PATTERN)]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (401, 403, 404, 409, 502, 503)
}


class CatalogOperation(BaseModel):
    operation_id: str
    method: str
    path: str
    summary: str


class CatalogItem(BaseModel):
    id: str
    name: str
    description: str
    version: int
    scopes: list[str]
    operations: list[CatalogOperation]
    available: bool
    enabled: bool
    enabled_by: str | None
    enabled_at: datetime | None

    @classmethod
    def of(cls, entry: CatalogEntry) -> "CatalogItem":
        c, e = entry.connector, entry.enablement
        return cls(
            id=c.id,
            name=c.name,
            description=c.description,
            version=c.version,
            scopes=list(c.scopes),
            operations=[
                CatalogOperation(
                    operation_id=o.operation_id, method=o.method, path=o.path, summary=o.summary
                )
                for o in c.operations
            ],
            available=entry.available,
            enabled=e is not None,
            enabled_by=e.enabled_by if e else None,
            enabled_at=e.enabled_at if e else None,
        )


class CatalogList(BaseModel):
    portal_url: str | None
    items: list[CatalogItem]


def _service(request: Request) -> CatalogService:
    service: CatalogService = request.app.state.catalog
    return service


@router.get("/v1/workspaces/{workspace_id}/catalog", responses=_errors)
async def list_catalog(request: Request, access: Reader) -> CatalogList:
    service = _service(request)
    entries = await anyio.to_thread.run_sync(service.entries, access.workspace_id)
    return CatalogList(portal_url=service.portal_url, items=[CatalogItem.of(e) for e in entries])


@router.put("/v1/workspaces/{workspace_id}/catalog/{catalog_id}", responses=_errors)
async def enable_catalog(catalog_id: CatalogId, request: Request, access: Manager) -> CatalogItem:
    entry = await anyio.to_thread.run_sync(
        lambda: _service(request).enable(
            access.workspace_id, catalog_id, actor=access.session.user_sub
        )
    )
    return CatalogItem.of(entry)


@router.delete(
    "/v1/workspaces/{workspace_id}/catalog/{catalog_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
async def disable_catalog(catalog_id: CatalogId, request: Request, access: Manager) -> None:
    await anyio.to_thread.run_sync(
        lambda: _service(request).disable(
            access.workspace_id, catalog_id, actor=access.session.user_sub
        )
    )
