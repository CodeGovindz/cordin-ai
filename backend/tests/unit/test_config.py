from typing import TYPE_CHECKING

import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cordin.core.config import Environment, Settings
from cordin.main import create_app

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


def test_defaults() -> None:
    settings = Settings()

    assert settings.env is Environment.DEV
    assert settings.log_level == "INFO"
    assert settings.service_name == "cordin-api"


def test_default_usage_limits_are_the_ones_tests_use() -> None:
    """ADR-0006 defaults: $5 platform, $2 user, $1 workspace a month; 2/5 active runs;
    10 starts a minute. Tests use `tests.support.usage.LIMITS`, which must match."""
    from cordin.main import usage_limits
    from tests.support.usage import LIMITS

    assert usage_limits(Settings()) == LIMITS


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORDIN_ENV", "prod")
    monkeypatch.setenv("CORDIN_LOG_LEVEL", "WARNING")

    settings = Settings()

    assert settings.env is Environment.PROD
    assert settings.log_level == "WARNING"


@pytest.mark.parametrize(
    ("name", "value"), [("CORDIN_ENV", "staging"), ("CORDIN_LOG_LEVEL", "LOUD")]
)
def test_invalid_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        Settings()


def test_settings_are_immutable() -> None:
    settings = Settings()

    with pytest.raises(ValidationError):
        settings.env = Environment.PROD  # type: ignore[misc]


@pytest.mark.parametrize(("env", "docs_status"), [(Environment.DEV, 200), (Environment.PROD, 404)])
def test_api_docs_only_outside_production(
    env: Environment, docs_status: int, bedrock_stub: tuple["BedrockRuntimeClient", Stubber]
) -> None:
    app = create_app(Settings(env=env), bedrock_runtime=bedrock_stub[0])
    with TestClient(app) as client:
        assert client.get("/docs").status_code == docs_status
        assert client.get("/openapi.json").status_code == docs_status
