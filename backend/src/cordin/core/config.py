"""Application settings, loaded from environment variables prefixed with ``CORDIN_``.

Secrets never belong here. Settings hold non-sensitive configuration only;
credentials come from IAM roles and AWS-managed secret stores.
"""

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CORDIN_",
        env_file=None,  # no implicit .env loading; configuration is explicit
        extra="forbid",
        frozen=True,
    )

    env: Environment = Environment.DEV
    log_level: LogLevel = "INFO"
    service_name: str = Field(default="cordin-api", min_length=1, max_length=64)

    aws_region: str = Field(default="us-east-1", pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    # Cheapest text model with a US cross-region inference profile; used only by the
    # deep health check. Must be an inference profile ID, not a base model ID.
    health_model_id: str = Field(
        default="us.amazon.nova-micro-v1:0", pattern=r"^[a-z]{2,6}\.[a-z0-9-]+\.[a-z0-9.:-]+$"
    )

    dynamodb_table: str = Field(default="cordin-dev", pattern=r"^[A-Za-z0-9_.-]{3,255}$")
    # Set only for DynamoDB Local. Restricted to loopback so a misconfiguration can never
    # send data, signed with throwaway credentials, to some other host.
    dynamodb_endpoint_url: str | None = Field(
        default=None, pattern=r"^http://(127\.0\.0\.1|localhost):\d{2,5}$"
    )

    # ---------------------------------------------------------------- sign-in (ADR-0003)
    # Cognito identifiers are not secret. The app client's secret is read from Cognito at
    # startup (DescribeUserPoolClient), never from configuration.
    auth_user_pool_id: str | None = Field(
        default=None, pattern=r"^[a-z]{2}(-[a-z]+)+-\d_[A-Za-z0-9]{1,55}$"
    )
    auth_client_id: str | None = Field(default=None, pattern=r"^[a-z0-9]{1,128}$")
    # Managed Login base URL, e.g. https://cordin-dev-auth.auth.us-east-1.amazoncognito.com
    auth_domain_url: str | None = Field(
        default=None, pattern=r"^https://[a-z0-9-]{1,63}\.auth\.[a-z0-9-]+\.amazoncognito\.com$"
    )
    auth_redirect_uri: str = Field(
        default="http://localhost:8000/auth/callback", pattern=r"^https?://[^\s?#]+$"
    )
    auth_post_logout_uri: str = Field(
        default="http://localhost:8000/", pattern=r"^https?://[^\s?#]+$"
    )
    # Google sign-in and linking; AuthStack must have the Google provider (stack output).
    auth_google_enabled: bool = False
    session_idle_minutes: int = Field(default=480, ge=5, le=24 * 60)
    # Cannot outlive the refresh token (7 days in AuthStack); rotation does not extend it.
    session_absolute_hours: int = Field(default=168, ge=1, le=168)

    # ---------------------------------------------------------------- publishing (ADR-0009)
    # "local": published versions run on the local Strands runner (development, tests).
    # "agentcore": publishing builds a harness per agent; invoke runs on it.
    publish_target: Literal["local", "agentcore"] = "local"
    # From the cordin-<stage>-agents stack outputs (not secret).
    agent_boundary_arn: str | None = Field(
        default=None, pattern=r"^arn:aws:iam::\d{12}:policy/[A-Za-z0-9+=,.@_/-]{1,128}$"
    )
    agent_role_path: str = Field(default="/cordin/dev/agents/", pattern=r"^/([A-Za-z0-9_-]+/)+$")
    harness_name_prefix: str = Field(default="cordin_dev_", pattern=r"^[a-z][a-z0-9_]{1,15}$")
    # The machine client for API key runs (ADR-0008). Its secret is read from Cognito.
    # The shared tool gateway (cordin-<stage>-tools stack outputs, ADR-0004a). Without
    # both, connectors are unavailable and agents with tools cannot be versioned.
    tools_gateway_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:gateway/([0-9a-z][-]?){1,48}-[a-z0-9]{10}$",
    )
    tools_policy_engine_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]*-[a-z0-9_]{10}$"
    )
    connector_secret_prefix: str = Field(
        default="cordin/dev/connectors/", pattern=r"^cordin/[a-z0-9]+/connectors/$"
    )
    credential_provider_prefix: str = Field(default="cordin-dev-", pattern=r"^cordin-[a-z0-9]+-$")
    # The per-user tool gateway and Consent Portal (cordin-<stage>-user-tools outputs,
    # Task 10b). Without them, catalog connectors (GitHub) are unavailable.
    user_tools_gateway_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:gateway/([0-9a-z][-]?){1,48}-[a-z0-9]{10}$",
    )
    exchange_provider_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:token-vault/default/oauth2credentialprovider/[A-Za-z0-9_-]{1,128}$",
    )
    exchange_secret_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+$",
    )
    consent_portal_url: str | None = Field(
        default=None,
        pattern=r"^https://[a-z0-9-]+\.consent-portal\.bedrock-agentcore\.[a-z0-9-]+\.amazonaws\.com$",
    )
    github_provider_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:bedrock-agentcore:[a-z0-9-]+:\d{12}:token-vault/default/oauth2credentialprovider/[A-Za-z0-9_-]{1,128}$",
    )
    # Reconnect requests for catalog connectors (cordin-<stage>-tool-filter output,
    # Task 10c2). Without it, POST /v1/me/connections/{id}/reconnect returns 503.
    reconnect_table: str | None = Field(default=None, pattern=r"^cordin-[a-z0-9]+-reconnect$")
    # The built-in tools hook and its rules (cordin-<stage>-tool-hook outputs, Task 11).
    # Without them, publishing a version with built-in tools fails its build.
    tool_hook_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:lambda:[a-z0-9-]+:\d{12}:function:cordin-[a-z0-9]+-tool-hook$",
    )
    tool_rules_table: str | None = Field(default=None, pattern=r"^cordin-[a-z0-9]+-tool-rules$")

    # Web connectors' fetch function and host table (cordin-<stage>-web-fetch outputs,
    # Task 11b). Without them, web connectors cannot be created.
    web_fetch_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws:lambda:[a-z0-9-]+:\d{12}:function:cordin-[a-z0-9]+-web-fetch$",
    )
    web_hosts_table: str | None = Field(default=None, pattern=r"^cordin-[a-z0-9]+-web-hosts$")
    # The role of knowledge connectors' knowledge bases (cordin-<stage>-tools output,
    # Task 12). Without it, knowledge connectors cannot be created.
    knowledge_role_arn: str | None = Field(
        default=None, pattern=r"^arn:aws:iam::\d{12}:role/cordin-[a-z0-9]+-knowledge$"
    )

    # Long-term memory (cordin-<stage>-memory output, Task 13). Without it, versions
    # that use memory cannot be published.
    memory_id: str | None = Field(
        default=None, pattern=r"^cordin_[a-z0-9]+_memory-[A-Za-z0-9]{10}$"
    )

    # ---------------------------------------------------------------- usage (ADR-0006)
    # Estimated model spend per calendar month (UTC), in US dollars. The platform budget
    # protects the AWS bill; the user budget stops one person spreading runs over many
    # workspaces. Owners may lower a workspace's budget, never raise it above this.
    budget_platform_monthly_usd: Decimal = Field(default=Decimal(5), ge=0, le=1000)
    budget_user_monthly_usd: Decimal = Field(default=Decimal(2), ge=0, le=1000)
    budget_workspace_monthly_usd: Decimal = Field(default=Decimal(1), ge=0, le=1000)
    max_active_runs_per_user: int = Field(default=2, ge=1, le=50)
    max_active_runs_per_workspace: int = Field(default=5, ge=1, le=200)
    run_starts_per_minute_per_user: int = Field(default=10, ge=1, le=600)

    # ---------------------------------------------------------------- hosting (ADR-0017)
    # Publish jobs go to this queue, for the worker function, instead of to threads.
    job_queue_url: str | None = Field(
        default=None,
        pattern=r"^https://sqs\.[a-z0-9-]+\.amazonaws\.com/\d{12}/[A-Za-z0-9_-]{1,80}$",
    )
    # The longest a run may take here: a function and a streamed response end at 15 minutes.
    run_cap_seconds: int | None = Field(default=None, ge=60, le=870)
    # The same for an answer sent in one piece: API Gateway drops a response that stays
    # silent for 5 minutes (Task 15b F126).
    reply_cap_seconds: int | None = Field(default=None, ge=60, le=870)
    # Send a comment on a quiet event stream this often.
    stream_keepalive_seconds: int | None = Field(default=None, ge=5, le=240)
    # All of a version's test cases must finish within this, so the worker is never cut off.
    evaluation_budget_seconds: int | None = Field(default=None, ge=60, le=1740)
    # The app's sign-in page. A failed sign-in goes back there; without it the API answers
    # with its usual error.
    sign_in_page_url: str | None = Field(default=None, pattern=r"^https://[a-z0-9.-]+/[a-z]+$")
    # Where the daily check writes to the owner. Without it, findings are only logged.
    alerts_topic_arn: str | None = Field(
        default=None, pattern=r"^arn:aws:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]{1,256}$"
    )

    @model_validator(mode="after")
    def _queue_needs_the_builder(self) -> Self:
        if self.job_queue_url is not None and self.publish_target != "agentcore":
            raise ValueError("job_queue_url needs publish_target=agentcore")
        return self

    @model_validator(mode="after")
    def _no_local_endpoint_in_prod(self) -> Self:
        if self.env is Environment.PROD and self.dynamodb_endpoint_url is not None:
            raise ValueError("dynamodb_endpoint_url (DynamoDB Local) is not allowed in prod")
        return self

    @model_validator(mode="after")
    def _auth_all_or_nothing(self) -> Self:
        given = [self.auth_user_pool_id, self.auth_client_id, self.auth_domain_url]
        if any(v is not None for v in given) and not all(v is not None for v in given):
            raise ValueError("auth_user_pool_id, auth_client_id and auth_domain_url go together")
        if (
            self.env is Environment.PROD
            and self.auth_enabled
            and not self.auth_redirect_uri.startswith("https://")
        ):
            raise ValueError("auth_redirect_uri must use https in prod")
        if self.auth_user_pool_id and not self.auth_user_pool_id.startswith(f"{self.aws_region}_"):
            raise ValueError("auth_user_pool_id is in a different region than aws_region")
        return self

    @model_validator(mode="after")
    def _agentcore_needs_its_settings(self) -> Self:
        if self.publish_target == "agentcore":
            missing = [
                name
                for name, value in (
                    ("auth_user_pool_id", self.auth_user_pool_id),
                    ("agent_boundary_arn", self.agent_boundary_arn),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"publish_target=agentcore needs {', '.join(missing)}")
        if (self.tool_hook_arn is None) != (self.tool_rules_table is None):
            raise ValueError("tool_hook_arn and tool_rules_table go together")
        if (self.web_fetch_arn is None) != (self.web_hosts_table is None):
            raise ValueError("web_fetch_arn and web_hosts_table go together")
        if (self.tools_gateway_arn is None) != (self.tools_policy_engine_id is None):
            raise ValueError("tools_gateway_arn and tools_policy_engine_id go together")
        if self.tools_gateway_arn is not None and self.publish_target != "agentcore":
            raise ValueError("the tool gateway needs publish_target=agentcore")
        user = [
            self.user_tools_gateway_arn,
            self.exchange_provider_arn,
            self.exchange_secret_arn,
            self.consent_portal_url,
        ]
        if any(v is not None for v in user) and not all(v is not None for v in user):
            raise ValueError(
                "user_tools_gateway_arn, exchange_provider_arn, exchange_secret_arn and "
                "consent_portal_url go together"
            )
        if self.user_tools_enabled and self.publish_target != "agentcore":
            raise ValueError("the per-user tool gateway needs publish_target=agentcore")
        if self.github_provider_arn is not None and not self.user_tools_enabled:
            raise ValueError("github_provider_arn needs the per-user tool gateway")
        return self

    @property
    def user_tools_enabled(self) -> bool:
        return self.user_tools_gateway_arn is not None

    @property
    def tools_enabled(self) -> bool:
        return self.tools_gateway_arn is not None

    @property
    def auth_enabled(self) -> bool:
        return self.auth_user_pool_id is not None

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are a development aid; they are off in production."""
        return self.env is not Environment.PROD

    @property
    def deep_health_enabled(self) -> bool:
        """Each deep check spends money. Until Task 5 adds an admin role, the route
        exists only outside production, so no anonymous caller can trigger it."""
        return self.env is not Environment.PROD


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
