"""Liveness endpoint. It reports only that the process is serving requests.

Deeper checks (model reachability) arrive in Task 2 as an admin-only endpoint,
so this public route never exposes infrastructure details.
"""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from cordin import __version__
from cordin.api.deps import AppSettings

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


@router.get("/health")
def health(settings: AppSettings) -> HealthResponse:
    return HealthResponse(status="ok", service=settings.service_name, version=__version__)
