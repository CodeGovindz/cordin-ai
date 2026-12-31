"""ASGI application factory.

Run locally:  uv run uvicorn cordin.main:create_app --factory --no-access-log
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import boto3
import httpx2
from botocore import UNSIGNED
from botocore.config import Config as BotoConfig
from fastapi import FastAPI

from cordin import __version__
from cordin.api import (
    agents,
    api_keys,
    auth,
    connections,
    connectors,
    health,
    lifecycle,
    runs,
    waitlist,
    workspaces,
)
from cordin.api import catalog as catalog_api
from cordin.api import conversations as conversations_api
from cordin.api import usage as usage_api
from cordin.core.config import Settings, get_settings
from cordin.core.errors import ErrorResponse, register_error_handlers
from cordin.core.http_guard import HttpGuardMiddleware
from cordin.core.logging import configure_logging
from cordin.core.request_context import RequestContextMiddleware
from cordin.domain.compiler import UserGateway
from cordin.domain.connectors import Resolver
from cordin.domain.usage import UsageLimits, usd_to_micro
from cordin.domain.workspaces import DEFAULT_WORKSPACE_NAME
from cordin.integrations.agentcore import bearer_client_factory
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuilderConfig
from cordin.integrations.agentcore_evaluations import AgentCoreScorer
from cordin.integrations.agentcore_knowledge import AgentCoreKnowledge
from cordin.integrations.agentcore_memory import AgentCoreMemory
from cordin.integrations.agentcore_tools import AgentCoreTools, ToolsConfig, WebFetch
from cordin.integrations.agentcore_user_tools import AgentCoreUserTools, UserToolsConfig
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
from cordin.integrations.job_queue import SqsJobRunner
from cordin.integrations.owner_alerts import Notify, owner_notifier
from cordin.integrations.reconnect import ReconnectRequests, create_reconnect_requests
from cordin.integrations.tool_rules import DynamoToolRules
from cordin.integrations.web_hosts import DynamoWebHosts
from cordin.repositories.agents import AgentRepository
from cordin.repositories.api_keys import ApiKeyRepository
from cordin.repositories.audit import AuditRepository
from cordin.repositories.catalog import CatalogRepository
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.conversations import ConversationRepository
from cordin.repositories.documents import DocumentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.run_texts import RunTextRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.sessions import SessionRepository
from cordin.repositories.usage import UsageRepository
from cordin.repositories.waitlist import WaitlistRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.base import Runner
from cordin.runners.harness import HarnessRunner, HarnessTarget
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.auth import AuthService
from cordin.services.catalog import CatalogService, UserToolBackend
from cordin.services.connectors import ConnectorService, ToolBackend
from cordin.services.conversations import ConversationService
from cordin.services.documents import DocumentService
from cordin.services.evaluation import CaseRunner
from cordin.services.publishing import (
    BackgroundJobRunner,
    Builder,
    LocalBuilder,
    PublishingService,
    Scorer,
)
from cordin.services.runs import Clock, HarnessRunnerFactory, RunService
from cordin.services.tools import ToolPinner

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_cognito_idp import CognitoIdentityProviderClient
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
    harness_runners: HarnessRunnerFactory | None = None,
    tools: ToolBackend | None = None,
    user_tools: UserToolBackend | None = None,
    connector_resolver: Resolver | None = None,
    reconnect: ReconnectRequests | None = None,
    memory: AgentCoreMemory | None = None,
    scorer: Scorer | None = None,
    notify_owner: Notify | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own settings and AWS clients."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        worker: BackgroundJobRunner | None = getattr(app.state, "job_runner", None)
        if worker is not None:
            worker.start()  # resumes unfinished publish jobs
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    app = FastAPI(
        title="Cordin AI API",
        lifespan=lifespan,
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
    if tools is None and settings.tools_enabled:
        tools = build_agentcore_tools(settings)
    if user_tools is None and settings.user_tools_enabled:
        user_tools = build_agentcore_user_tools(settings)
    if builder is None and settings.publish_target == "agentcore":
        builder = build_agentcore_builder(
            settings,
            tools if isinstance(tools, AgentCoreTools) else None,
            user_tools if isinstance(user_tools, AgentCoreUserTools) else None,
        )
    connector_repository = ConnectorRepository(
        dynamodb, settings.dynamodb_table, clock=app.state.clock
    )
    documents = DocumentRepository(dynamodb, settings.dynamodb_table, clock=app.state.clock)
    app.state.connectors = ConnectorService(
        connector_repository,
        app.state.lifecycle,
        tools,
        clock=app.state.clock,
        documents=documents,
        resolve=connector_resolver,
    )
    app.state.documents = DocumentService(
        connector_repository,
        documents,
        tools.knowledge if tools is not None else None,
        clock=app.state.clock,
    )
    app.state.catalog = CatalogService(
        CatalogRepository(dynamodb, settings.dynamodb_table, clock=app.state.clock),
        app.state.lifecycle,
        user_tools,
    )
    app.state.tool_pinner = ToolPinner(app.state.connectors, app.state.catalog)
    if reconnect is None and settings.reconnect_table:
        reconnect = create_reconnect_requests(
            settings.reconnect_table, settings.aws_region, app.state.clock
        )
    app.state.reconnect = reconnect
    if memory is None and settings.memory_id is not None:
        memory = AgentCoreMemory(
            data=boto3.session.Session(region_name=settings.aws_region).client("bedrock-agentcore"),
            memory_id=settings.memory_id,
        )
    conversations = ConversationRepository(dynamodb, settings.dynamodb_table, clock=app.state.clock)
    app.state.run_texts = RunTextRepository(
        dynamodb, settings.dynamodb_table, clock=app.state.clock
    )
    app.state.conversations = ConversationService(
        app.state.agent_repository, conversations, memory, app.state.run_texts
    )
    app.state.publishing = PublishingService(
        app.state.agent_repository,
        app.state.lifecycle,
        app.state.workspaces,
        builder or LocalBuilder(),
        app.state.tool_pinner,
        memory=memory,
        texts=app.state.run_texts,
    )
    if settings.job_queue_url is not None:
        # Hosted: a worker function runs the jobs (ADR-0017).
        sqs = boto3.session.Session(region_name=settings.aws_region).client("sqs")
        app.state.publishing.runner = SqsJobRunner(sqs, settings.job_queue_url)
    elif settings.publish_target == "agentcore":
        # Builds take minutes: run them on worker threads, resumed after a restart.
        app.state.job_runner = BackgroundJobRunner(
            app.state.publishing, app.state.lifecycle, clock=app.state.clock
        )
        app.state.publishing.runner = app.state.job_runner
    if harness_runners is None and settings.auth_enabled:
        harness_runners = harness_runner_factory(settings)
    app.state.waitlist = WaitlistRepository(dynamodb, settings.dynamodb_table)
    app.state.notify_owner = notify_owner or owner_notifier(settings)
    app.state.api_keys = ApiKeyRepository(dynamodb, settings.dynamodb_table, clock=app.state.clock)
    app.state.run_service = RunService(
        app.state.agent_repository,
        app.state.lifecycle,
        app.state.run_repository,
        runner or LocalStrandsRunner(bedrock_model_factory(settings.aws_region)),
        app.state.usage,
        app.state.usage_limits,
        app.state.clock,
        harness_runners=harness_runners,
        conversations=conversations,
        memory=memory,
        run_cap_seconds=settings.run_cap_seconds,
        reply_cap_seconds=settings.reply_cap_seconds,
        texts=app.state.run_texts,
    )
    # Test cases run through the run service (Task 14).
    app.state.publishing.evaluator = CaseRunner(
        app.state.run_service,
        app.state.run_repository,
        budget_seconds=settings.evaluation_budget_seconds,
    )
    if scorer is None and settings.publish_target == "agentcore":
        aws = boto3.session.Session(region_name=settings.aws_region)
        scorer = AgentCoreScorer(logs=aws.client("logs"), data=aws.client("bedrock-agentcore"))
    app.state.publishing.scorer = scorer

    register_error_handlers(app)
    # Inside the request context, so a refused body still gets a request ID and a log line.
    app.add_middleware(HttpGuardMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    if settings.deep_health_enabled:
        app.include_router(health.deep_router)
    app.include_router(auth.router)
    app.include_router(workspaces.router)
    app.include_router(agents.router)
    app.include_router(lifecycle.router)
    app.include_router(runs.router)
    app.include_router(conversations_api.router)
    app.include_router(usage_api.router)
    app.include_router(api_keys.router)
    app.include_router(connectors.router)
    app.include_router(catalog_api.router)
    app.include_router(connections.router)
    app.include_router(waitlist.router)
    return app


def _cognito(settings: Settings) -> "CognitoIdentityProviderClient":
    return boto3.session.Session(region_name=settings.aws_region).client("cognito-idp")


def _issuer(settings: Settings) -> str:
    return f"https://cognito-idp.{settings.aws_region}.amazonaws.com/{settings.auth_user_pool_id}"


def harness_runner_factory(settings: Settings) -> HarnessRunnerFactory:
    clients = bearer_client_factory(settings.aws_region)
    portal = settings.consent_portal_url

    def build(target: HarnessTarget, token: str | None) -> Runner:
        source = None if token is None else (lambda: token)
        return HarnessRunner(target, source, clients, portal_url=portal)

    return build


def build_agentcore_tools(settings: Settings) -> AgentCoreTools:
    """The shared tool gateway (ADR-0004a)."""
    gateway_arn, engine = settings.tools_gateway_arn, settings.tools_policy_engine_id
    if gateway_arn is None or engine is None:
        raise ValueError("the tool gateway needs its ARN and policy engine ID")
    session = boto3.session.Session(region_name=settings.aws_region)
    config = ToolsConfig(
        stage=settings.agent_role_path.strip("/").split("/")[1],
        gateway_id=gateway_arn.rsplit("/", 1)[1],
        gateway_arn=gateway_arn,
        policy_engine_id=engine,
        secret_prefix=settings.connector_secret_prefix,
        provider_prefix=settings.credential_provider_prefix,
    )
    web = None
    if settings.web_fetch_arn is not None and settings.web_hosts_table is not None:
        store = DynamoWebHosts(session.client("dynamodb"), settings.web_hosts_table)
        web = WebFetch(function_arn=settings.web_fetch_arn, hosts=store)
    knowledge = None
    if settings.knowledge_role_arn is not None:
        knowledge = AgentCoreKnowledge(
            agent=session.client("bedrock-agent"),
            role_arn=settings.knowledge_role_arn,
            stage=config.stage,
        )
    return AgentCoreTools(
        config,
        control=session.client("bedrock-agentcore-control"),
        secrets=session.client("secretsmanager"),
        web=web,
        knowledge=knowledge,
    )


def build_agentcore_user_tools(settings: Settings) -> AgentCoreUserTools:
    """The per-user tool gateway and Consent Portal (Task 10b)."""
    gateway_arn = settings.user_tools_gateway_arn
    provider, secret = settings.exchange_provider_arn, settings.exchange_secret_arn
    portal = settings.consent_portal_url
    if gateway_arn is None or provider is None or secret is None or portal is None:
        raise ValueError("the per-user tool gateway settings are incomplete")
    providers = {"github": settings.github_provider_arn} if settings.github_provider_arn else {}
    config = UserToolsConfig(
        gateway=UserGateway(
            gateway_arn=gateway_arn, exchange_provider_arn=provider, exchange_secret_arn=secret
        ),
        gateway_id=gateway_arn.rsplit("/", 1)[1],
        portal_url=portal,
        providers=providers,
    )
    session = boto3.session.Session(region_name=settings.aws_region)
    return AgentCoreUserTools(config, control=session.client("bedrock-agentcore-control"))


def build_agentcore_builder(
    settings: Settings,
    tools: AgentCoreTools | None = None,
    user_tools: AgentCoreUserTools | None = None,
) -> AgentCoreBuilder:
    """One harness and execution role per published agent (ADR-0009)."""
    if settings.auth_client_id is None or settings.agent_boundary_arn is None:
        raise ValueError("the AgentCore builder needs the BFF client and boundary")
    session = boto3.session.Session(region_name=settings.aws_region)
    account = str(session.client("sts").get_caller_identity()["Account"])
    stage = settings.agent_role_path.strip("/").split("/")[1]
    config = BuilderConfig(
        region=settings.aws_region,
        account=account,
        stage=stage,
        harness_prefix=settings.harness_name_prefix,
        role_path=settings.agent_role_path,
        boundary_arn=settings.agent_boundary_arn,
        discovery_url=f"{_issuer(settings)}/.well-known/openid-configuration",
        member_client_id=settings.auth_client_id,
    )
    return AgentCoreBuilder(
        config,
        control=session.client("bedrock-agentcore-control"),
        iam=session.client("iam"),
        logs=session.client("logs"),
        bedrock=session.client("bedrock"),
        tools=tools,
        user_tools=user_tools,
        # Built-in tools (Task 11): their hook and its rules table, if deployed.
        tool_hook_arn=settings.tool_hook_arn,
        tool_rules=(
            DynamoToolRules(session.client("dynamodb"), settings.tool_rules_table)
            if settings.tool_rules_table
            else None
        ),
    )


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
        CognitoOAuth(
            config,
            httpx2.Client(follow_redirects=False),
            # Unsigned: a public user pool API, authorized by the client secret.
            boto3.session.Session(region_name=settings.aws_region).client(
                "cognito-idp", config=BotoConfig(signature_version=UNSIGNED)
            ),
        ),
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
