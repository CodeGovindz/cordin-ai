"""A member's own connections to catalog connectors (Task 10c2, ADR-0004d).

    POST /v1/me/connections/{catalog_id}/reconnect   signed-in member, for themselves

After a member revokes Cordin at the provider (GitHub), AgentCore keeps the dead token
and their tool calls fail without a consent link (Task 10c F57). This asks Cordin to
drop it: the member's next run that calls the connector returns `consent_required`,
the portal shows the connector as Not connected, and the member chooses Connect there
(F58: the portal completes only connections it starts). The request expires after 10
minutes if no run uses it.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Path, Request
from pydantic import BaseModel

from cordin.api.security import CurrentSession
from cordin.core.errors import ErrorResponse, NotFoundError, ServiceBusyError
from cordin.domain.catalog import CATALOG, CATALOG_ID_PATTERN
from cordin.integrations.reconnect import ReconnectRequests

router = APIRouter(tags=["connections"])

CatalogId = Annotated[str, Path(pattern=CATALOG_ID_PATTERN)]
_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (401, 403, 404, 503)
}


class UnknownConnectorError(NotFoundError):
    code = "connector_not_found"

    def __init__(self) -> None:
        super().__init__("There is no catalog connector with that ID.")


class ReconnectUnavailableError(ServiceBusyError):
    code = "reconnect_unavailable"

    def __init__(self) -> None:
        super().__init__("Reconnecting is not configured on this server.")


class ReconnectResponse(BaseModel):
    connector: str
    expires_at: datetime
    next_step: str


@router.post(
    "/v1/me/connections/{catalog_id}/reconnect",
    status_code=HTTPStatus.ACCEPTED,
    responses=_errors,
)
async def reconnect(
    catalog_id: CatalogId, session: CurrentSession, request: Request
) -> ReconnectResponse:
    connector = CATALOG.get(catalog_id)
    if connector is None:
        raise UnknownConnectorError()
    requests: ReconnectRequests | None = request.app.state.reconnect
    if requests is None:
        raise ReconnectUnavailableError()
    expires = await anyio.to_thread.run_sync(lambda: requests.request(session.user_sub, catalog_id))
    return ReconnectResponse(
        connector=catalog_id,
        expires_at=expires,
        next_step=(
            f"Run an agent that uses {connector.name} within 10 minutes. It returns "
            "consent_required; then open the Consent Portal and choose Connect."
        ),
    )
