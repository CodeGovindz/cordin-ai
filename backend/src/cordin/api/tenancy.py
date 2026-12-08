"""Who is calling. Temporary: replaced by authenticated sessions in Task 5."""

from typing import Annotated

from fastapi import Depends, Header

from cordin.api.deps import AppSettings
from cordin.core.errors import UnauthenticatedError
from cordin.domain.tenancy import TENANT_ID_PATTERN

DEV_TENANT_HEADER = "X-Dev-Tenant-Id"


def _current_tenant(
    settings: AppSettings,
    x_dev_tenant_id: Annotated[
        str | None,
        Header(
            alias=DEV_TENANT_HEADER,
            pattern=TENANT_ID_PATTERN,
            description="Development only. Removed when real authentication lands.",
        ),
    ] = None,
) -> str:
    if not settings.dev_tenant_header_enabled:
        raise UnauthenticatedError("Authentication is not configured.")
    if x_dev_tenant_id is None:
        raise UnauthenticatedError(f"Missing {DEV_TENANT_HEADER} header.")
    return x_dev_tenant_id


CurrentTenant = Annotated[str, Depends(_current_tenant)]
