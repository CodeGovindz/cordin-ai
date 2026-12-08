"""ASGI application factory.

Run locally:  uv run uvicorn cordin.main:create_app --factory --no-access-log
"""

from typing import TYPE_CHECKING

from fastapi import FastAPI

from cordin import __version__
from cordin.api import agents, health, runs
from cordin.core.config import Settings, get_settings
from cordin.core.errors import ErrorResponse, register_error_handlers
from cordin.core.logging import configure_logging
from cordin.core.request_context import RequestContextMiddleware
from cordin.integrations.bedrock import create_runtime_client
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.repositories.agents import AgentRepository
from cordin.repositories.runs import RunRepository
from cordin.runners.base import Runner
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.test_chat import TestChatService

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_dynamodb import DynamoDBClient


def create_app(
    settings: Settings | None = None,
    *,
    bedrock_runtime: "BedrockRuntimeClient | None" = None,
    dynamodb: "DynamoDBClient | None" = None,
    runner: Runner | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own settings and AWS clients."""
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
    # botocore resolves the credential chain when a client is created (refreshable
    # providers such as `aws login` fetch lazily), so this runs once at startup.
    app.state.bedrock_runtime = bedrock_runtime or create_runtime_client(settings.aws_region)
    dynamodb = dynamodb or create_dynamodb_client(settings)
    app.state.agent_repository = AgentRepository(dynamodb, settings.dynamodb_table)
    app.state.run_repository = RunRepository(dynamodb, settings.dynamodb_table)
    app.state.test_chat = TestChatService(
        app.state.agent_repository,
        app.state.run_repository,
        runner or LocalStrandsRunner(bedrock_model_factory(settings.aws_region)),
    )

    register_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    if settings.deep_health_enabled:
        app.include_router(health.deep_router)
    app.include_router(agents.router)
    app.include_router(runs.router)
    return app
