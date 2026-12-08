"""Application settings, loaded from environment variables prefixed with ``CORDIN_``.

Secrets never belong here. Settings hold non-sensitive configuration only;
credentials come from IAM roles and AWS-managed secret stores.
"""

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

    @model_validator(mode="after")
    def _no_local_endpoint_in_prod(self) -> Self:
        if self.env is Environment.PROD and self.dynamodb_endpoint_url is not None:
            raise ValueError("dynamodb_endpoint_url (DynamoDB Local) is not allowed in prod")
        return self

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are a development aid; they are off in production."""
        return self.env is not Environment.PROD

    @property
    def dev_tenant_header_enabled(self) -> bool:
        """Until Task 5 adds real authentication, outside production the tenant comes
        from the X-Dev-Tenant-Id header. In production there is no way to supply one."""
        return self.env is not Environment.PROD

    @property
    def deep_health_enabled(self) -> bool:
        """Each deep check spends money. Until Task 5 adds an admin role, the route
        exists only outside production, so no anonymous caller can trigger it."""
        return self.env is not Environment.PROD


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
