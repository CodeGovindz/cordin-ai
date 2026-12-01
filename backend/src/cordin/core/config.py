"""Application settings, loaded from environment variables prefixed with ``CORDIN_``.

Secrets never belong here. Settings hold non-sensitive configuration only;
credentials come from IAM roles and AWS-managed secret stores.
"""

from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field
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

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are a development aid; they are off in production."""
        return self.env is not Environment.PROD


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
