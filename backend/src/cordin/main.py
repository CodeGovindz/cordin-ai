"""ASGI application factory.

Run locally:  uv run uvicorn cordin.main:create_app --factory --no-access-log
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import boto3
import httpx2
from fastapi import FastAPI

from cordin import __version__
from cordin.api import agents, api_keys, auth, health, lifecycle, runs, workspaces
from cordin.api import usage as usage_api
from cordin.core.config import Settings, get_settings
from cordin.core.errors import ErrorResponse, register_error_handlers
from cordin.core.logging import configure_logging
from cordin.core.request_context import RequestContextMiddleware
from cordin.domain.usage import UsageLimits, usd_to_micro
from cordin.domain.workspaces import DEFAULT_WORKSPACE_NAME
from cordin.integrations.bedrock import create_runtime_client
from cordin.integrations.cognito import (
    CognitoConfig,
    CognitoOAuth,
    JwksSigningKeys,
    TokenVerifier,
    load_client_secret,
)
from cordin.integrations.cognito_admin import CognitoUserDirectory
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.repositories.agents import AgentRepository
from cordin.repositories.api_keys import ApiKeyRepository
from cordin.repositories.audit import AuditRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.sessions import SessionRepository
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.base import Runner
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.auth import AuthService
from cordin.services.publishing import Builder, LocalBuilder, PublishingService
from cordin.services.runs import Clock, RunService

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_dynamodb import DynamoDBClient


def create_app(
    settings: Settings | None = None,
    *,
    bedrock_runtime: "BedrockRuntimeClient | None" = None,
    dynamodb: "DynamoDBClient | None" = None,
    runner: Runner | None = None,
    auth_service: AuthService | None = None,
    usage: UsageRepository | None = None,
    clock: Clock | None = None,
    builder: Builder | None = None,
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
    sessions = SessionRepository(dynamodb, settings.dynamodb_table)
    app.state.workspaces = WorkspaceRepository(dynamodb, settings.dynamodb_table)
    if auth_service is None and settings.auth_enabled:
        auth_service = build_auth_service(settings, sessions, app.state.workspaces)
    app.state.auth = auth_service
    app.state.usage = usage or UsageRepository(dynamodb, settings.dynamodb_table)
    app.state.usage_limits = usage_limits(settings)
    app.state.clock = clock or (lambda: datetime.now(UTC))
    app.state.audit = AuditRepository(dynamodb, settings.dynamodb_table)
    app.state.lifecycle = LifecycleRepository(
        dynamodb, settings.dynamodb_table, clock=app.state.clock
    )
    app.state.publishing = PublishingService(
        app.state.agent_repository,
        app.state.lifecycle,
        app.state.workspaces,
        builder or LocalBuilder(),
    )
    app.state.api_keys = ApiKeyRepository(dynamodb, settings.dynamodb_table, clock=app.state.clock)
    app.state.run_service = RunService(
        app.state.agent_repository,
        app.state.lifecycle,
        app.state.run_repository,
        runner or LocalStrandsRunner(bedrock_model_factory(settings.aws_region)),
        app.state.usage,
        app.state.usage_limits,
        app.state.clock,
    )

    register_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    if settings.deep_health_enabled:
        app.include_router(health.deep_router)
    app.include_router(auth.router)
    app.include_router(workspaces.router)
    app.include_router(agents.router)
    app.include_router(lifecycle.router)
    app.include_router(runs.router)
    app.include_router(usage_api.router)
    app.include_router(api_keys.router)
    return app


def usage_limits(settings: Settings) -> UsageLimits:
    return UsageLimits(
        platform_monthly_micro_usd=usd_to_micro(settings.budget_platform_monthly_usd),
        user_monthly_micro_usd=usd_to_micro(settings.budget_user_monthly_usd),
        workspace_monthly_micro_usd=usd_to_micro(settings.budget_workspace_monthly_usd),
        max_active_runs_per_user=settings.max_active_runs_per_user,
        max_active_runs_per_workspace=settings.max_active_runs_per_workspace,
        run_starts_per_minute_per_user=settings.run_starts_per_minute_per_user,
    )


def default_workspace_provisioner(
    repo: WorkspaceRepository,
) -> "Callable[[str, str | None], str]":
    def provision(user_sub: str, email: str | None) -> str:
        return repo.ensure_default(user_sub, email, DEFAULT_WORKSPACE_NAME)

    return provision


def build_auth_service(
    settings: Settings, sessions: SessionRepository, workspaces: WorkspaceRepository
) -> AuthService:
    """Cognito-backed sign-in. Reads the app client's secret from Cognito once, at
    startup (it is never configuration), and verifies tokens against the pool's keys."""
    pool_id, client_id, domain_url = (
        settings.auth_user_pool_id,
        settings.auth_client_id,
        settings.auth_domain_url,
    )
    if pool_id is None or client_id is None or domain_url is None:
        raise ValueError("auth settings are incomplete")
    idp = boto3.session.Session(region_name=settings.aws_region).client("cognito-idp")
    config = CognitoConfig(
        region=settings.aws_region,
        user_pool_id=pool_id,
        client_id=client_id,
        client_secret=load_client_secret(idp, pool_id, client_id),
        domain_url=domain_url,
        redirect_uri=settings.auth_redirect_uri,
        post_logout_uri=settings.auth_post_logout_uri,
    )
    return AuthService(
        CognitoOAuth(config, httpx2.Client(follow_redirects=False)),
        TokenVerifier(
            issuer=config.issuer, client_id=client_id, keys=JwksSigningKeys(config.jwks_url)
        ),
        sessions,
        provision=default_workspace_provisioner(workspaces),
        idle_timeout=timedelta(minutes=settings.session_idle_minutes),
        absolute_timeout=timedelta(hours=settings.session_absolute_hours),
        directory=CognitoUserDirectory(idp, pool_id),
        google_enabled=settings.auth_google_enabled,
    )
