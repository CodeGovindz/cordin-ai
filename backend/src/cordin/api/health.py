"""Health endpoints.

``/health`` is public liveness: it reports only that the process serves requests.
``/health/deep`` checks that a Bedrock model answers. It costs a fraction of a cent per
call, so it is mounted only outside production until Task 5 adds an admin role.
"""

from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel

from cordin import __version__
from cordin.api.deps import AppSettings, BedrockRuntime
from cordin.integrations.bedrock import ping_model

router = APIRouter(tags=["health"])
deep_router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ModelCheck(BaseModel):
    model_id: str
    reachable: bool
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    error_code: str | None


class DeepHealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    model: ModelCheck


@router.get("/health")
def health(settings: AppSettings) -> HealthResponse:
    return HealthResponse(status="ok", service=settings.service_name, version=__version__)


@deep_router.get(
    "/health/deep",
    responses={HTTPStatus.SERVICE_UNAVAILABLE: {"model": DeepHealthResponse}},
)
def deep_health(
    settings: AppSettings, bedrock: BedrockRuntime, response: Response
) -> DeepHealthResponse:
    # Sync route: FastAPI runs it in a worker thread, so the blocking boto3 call
    # does not stall the event loop.
    ping = ping_model(bedrock, settings.health_model_id)
    if not ping.reachable:
        response.status_code = HTTPStatus.SERVICE_UNAVAILABLE
    return DeepHealthResponse(
        status="ok" if ping.reachable else "degraded",
        model=ModelCheck(
            model_id=ping.model_id,
            reachable=ping.reachable,
            latency_ms=ping.latency_ms,
            input_tokens=ping.input_tokens,
            output_tokens=ping.output_tokens,
            error_code=ping.error_code,
        ),
    )
