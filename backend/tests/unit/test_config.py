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


GATEWAY = "arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/cordin-dev-tools-abcdefghij"
AGENTCORE = {
    "publish_target": "agentcore",
    "auth_user_pool_id": "us-east-1_abc",
    "auth_client_id": "bff",
    "auth_domain_url": "https://cordin-dev-auth.auth.us-east-1.amazoncognito.com",
    "auth_invoker_client_id": "invoker",
    "agent_boundary_arn": "arn:aws:iam::000000000000:policy/cordin-dev-agent-boundary",
}


def test_the_tool_gateway_needs_its_policy_engine_and_agentcore() -> None:
    engine = "cordin_dev_tools-abcdefghij"
    ok = Settings.model_validate(
        {**AGENTCORE, "tools_gateway_arn": GATEWAY, "tools_policy_engine_id": engine}
    )
    assert ok.tools_enabled
    with pytest.raises(ValidationError, match="go together"):
        Settings.model_validate({**AGENTCORE, "tools_gateway_arn": GATEWAY})
    with pytest.raises(ValidationError, match="publish_target=agentcore"):
        Settings(tools_gateway_arn=GATEWAY, tools_policy_engine_id=engine)
    assert not Settings().tools_enabled


USER_TOOLS = {
    "user_tools_gateway_arn": "arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/"
    "cordin-dev-user-tools-abcdefghij",
    "exchange_provider_arn": "arn:aws:bedrock-agentcore:us-east-1:000000000000:token-vault/"
    "default/oauth2credentialprovider/cordin-dev-exchange",
    "exchange_secret_arn": "arn:aws:secretsmanager:us-east-1:000000000000:secret:"
    "cordin/dev/cognito/exchange-AbCdEf",
    "consent_portal_url": "https://cordin-dev-user-tools.consent-portal.bedrock-agentcore."
    "us-east-1.amazonaws.com",
}


def test_the_user_tool_settings_go_together() -> None:
    assert Settings.model_validate({**AGENTCORE, **USER_TOOLS}).user_tools_enabled
    partial = {k: v for k, v in USER_TOOLS.items() if k != "consent_portal_url"}
    with pytest.raises(ValidationError, match="go together"):
        Settings.model_validate({**AGENTCORE, **partial})
    with pytest.raises(ValidationError, match="publish_target=agentcore"):
        Settings.model_validate(USER_TOOLS)
    github = {"github_provider_arn": USER_TOOLS["exchange_provider_arn"]}
    with pytest.raises(ValidationError, match="per-user tool gateway"):
        Settings.model_validate({**AGENTCORE, **github})
    with pytest.raises(ValidationError):
        Settings.model_validate(
            {**AGENTCORE, **USER_TOOLS, "consent_portal_url": "https://evil.example.com"}
        )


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
