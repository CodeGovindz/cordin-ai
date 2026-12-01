"""ASGI application factory.

Run locally:  uv run uvicorn cordin.main:create_app --factory --no-access-log
"""

from fastapi import FastAPI

from cordin import __version__
from cordin.api import health
from cordin.core.config import Settings, get_settings
from cordin.core.errors import ErrorResponse, register_error_handlers
from cordin.core.logging import configure_logging
from cordin.core.request_context import RequestContextMiddleware


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="Cordin AI API",
        version=__version__,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        responses={
            422: {"model": ErrorResponse, "description": "Validation error"},
            500: {"model": ErrorResponse, "description": "Unexpected error"},
        },
    )
    app.state.settings = settings

    register_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    return app
