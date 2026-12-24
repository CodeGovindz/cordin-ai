"""UserToolsStack and the per-user tool clients (Task 10b, ADR-0003 decisions 4-6)."""

import json
from dataclasses import replace
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.auth_stack import EXCHANGE_CLIENT_NAME, PORTAL_CLIENT_NAME, AuthStack
from cordin_infra.config import DEV, REGION, StageConfig
from cordin_infra.user_tools_stack import UserToolsStack

GITHUB = DEV  # dev has the GitHub OAuth App (Task 10b)
WITHOUT_GITHUB = replace(DEV, github_secret_name=None)


def stacks(stage: StageConfig) -> tuple[Template, Template]:
    app = cdk.App()
    env = cdk.Environment(region=REGION)
    auth = AuthStack(app, "test-auth", stage=stage, env=env)
    tools = UserToolsStack(app, "test-user-tools", stage=stage, auth=auth, env=env)
    return Template.from_stack(auth), Template.from_stack(tools)


@pytest.fixture(scope="module")
def built() -> tuple[Template, Template]:
    return stacks(GITHUB)


def only(template: Template, kind: str) -> dict[str, Any]:
    (resource,) = template.find_resources(kind).values()
    props: dict[str, Any] = resource["Properties"]
    return props


def client(template: Template, name: str) -> dict[str, Any]:
    for resource in template.find_resources("AWS::Cognito::UserPoolClient").values():
        if resource["Properties"].get("ClientName") == name:
            props: dict[str, Any] = resource["Properties"]
            return props
    raise AssertionError(f"no client {name}")


def role(template: Template, name: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    roles = template.find_resources("AWS::IAM::Role")
    (logical, found) = next((k, v) for k, v in roles.items() if v["Properties"]["RoleName"] == name)
    for policy in template.find_resources("AWS::IAM::Policy").values():
        if {"Ref": logical} in policy["Properties"]["Roles"]:
            statements = policy["Properties"]["PolicyDocument"]["Statement"]
            return found["Properties"], {s["Sid"]: s for s in statements}
    raise AssertionError(f"no policy for {name}")


# ----------------------------------------------------------------- Cognito clients


def test_exchange_client_only_impersonates(built: tuple[Template, Template]) -> None:
    exchange = client(built[0], EXCHANGE_CLIENT_NAME)
    assert exchange["ExplicitAuthFlows"] == ["ALLOW_TOKEN_EXCHANGE_IMPERSONATION"]
    assert exchange["GenerateSecret"] is True
    assert exchange["AllowedOAuthFlows"] == ["client_credentials"]  # required, unused
    assert "GatewayResourceServer" in json.dumps(exchange["AllowedOAuthScopes"])
    assert len(exchange["AllowedOAuthScopes"]) == 1


def test_portal_client_signs_in_on_the_portal_only(built: tuple[Template, Template]) -> None:
    portal = client(built[0], PORTAL_CLIENT_NAME)
    assert portal["AllowedOAuthFlows"] == ["code"]
    # F45: the portal's host is the gateway's ID, not its name.
    assert portal["CallbackURLs"] == [
        f"https://{DEV.user_tools_gateway_id}.consent-portal.bedrock-agentcore.us-east-1"
        ".amazonaws.com/callback"
    ]
    assert "cordin-gateway/invoke" not in portal["AllowedOAuthScopes"]
    assert portal["ExplicitAuthFlows"] == ["ALLOW_CUSTOM_AUTH"]


# ----------------------------------------------------------------- gateway


def test_gateway_accepts_only_exchanged_and_portal_tokens(
    built: tuple[Template, Template],
) -> None:
    gateway = only(built[1], "AWS::BedrockAgentCore::Gateway")
    assert gateway["Name"] == "cordin-dev-user-tools"
    assert gateway["AuthorizerType"] == "CUSTOM_JWT"
    jwt = gateway["AuthorizerConfiguration"]["CustomJWTAuthorizer"]
    assert len(jwt["AllowedClients"]) == 2
    text = json.dumps(jwt["AllowedClients"])
    assert "ExchangeClient" in text
    assert "PortalClient" in text
    assert "BffClient" not in text  # R2b F14: the backend's member tokens are refused
    assert "AllowedAudience" not in jwt
    assert "2025-11-25" in gateway["ProtocolConfiguration"]["Mcp"]["SupportedVersions"]
    assert gateway["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"
    assert "ExceptionLevel" not in gateway


def test_cedar_permits_tool_calls_only_with_exchanged_tokens(
    built: tuple[Template, Template],
) -> None:
    policy = only(built[1], "AWS::BedrockAgentCore::Policy")
    statement = json.dumps(policy["Definition"]["Cedar"]["Statement"])
    assert "principal is AgentCore::OAuthUser" in statement
    assert 'principal.getTag(\\"client_id\\") ==' in statement
    assert "ExchangeClient" in statement
    # A client-credentials token from the exchange client names no member (Task 10d).
    assert 'principal.hasTag(\\"username\\")' in statement
    assert "forbid" not in statement


def test_gateway_role_reads_only_github_tokens(built: tuple[Template, Template]) -> None:
    trust, statements = role(built[1], "cordin-dev-user-tools-gateway")
    assert "gateway/cordin-dev-user-tools-*" in json.dumps(trust["AssumeRolePolicyDocument"])
    assert set(statements) == {
        "WorkloadToken",
        "UserOauthTokens",
        "GithubClientSecret",
        "PolicyEngine",
    }
    assert "oauth2credentialprovider/cordin-dev-github" in json.dumps(
        statements["UserOauthTokens"]["Resource"]
    )
    assert "secret:cordin/dev/github-oauth-*" in json.dumps(
        statements["GithubClientSecret"]["Resource"]
    )


# ----------------------------------------------------------------- providers and portal


def providers(template: Template) -> dict[str, dict[str, Any]]:
    found = template.find_resources("AWS::BedrockAgentCore::OAuth2CredentialProvider")
    return {r["Properties"]["Name"]: r["Properties"] for r in found.values()}


def test_client_secrets_are_external_references(built: tuple[Template, Template]) -> None:
    found = providers(built[1])
    assert set(found) == {"cordin-dev-exchange", "cordin-dev-portal-idp", "cordin-dev-github"}
    for props in found.values():
        config = next(iter(props["Oauth2ProviderConfigInput"].values()))
        assert config["ClientSecretSource"] == "EXTERNAL"
        assert "ClientSecret" not in config
    exchange = found["cordin-dev-exchange"]["Oauth2ProviderConfigInput"]
    obo = exchange["CustomOauth2ProviderConfig"]["OnBehalfOfTokenExchangeConfig"]
    assert obo == {
        "GrantType": "TOKEN_EXCHANGE",
        "TokenExchangeGrantTypeConfig": {"ActorTokenContent": "NONE"},
    }
    portal = found["cordin-dev-portal-idp"]["Oauth2ProviderConfigInput"]
    assert "OnBehalfOfTokenExchangeConfig" not in portal["CustomOauth2ProviderConfig"]


def test_github_client_id_is_a_deploy_time_reference(built: tuple[Template, Template]) -> None:
    config = providers(built[1])["cordin-dev-github"]["Oauth2ProviderConfigInput"]
    client_id = json.dumps(config["GithubOauth2ProviderConfig"]["ClientId"])
    assert "resolve:secretsmanager:cordin/dev/github-oauth" in client_id


def test_portal_signs_in_with_the_portal_provider(built: tuple[Template, Template]) -> None:
    portal = only(built[1], "AWS::BedrockAgentCore::ConsentPortal")
    assert portal["Name"] == "cordin-dev-user-tools"
    assert portal["IdpConfig"]["Scopes"] == ["openid", "email", "profile"]
    assert "PortalProvider" in json.dumps(portal["IdpConfig"]["CredentialProviderArn"])
    assert portal["Sources"][0]["Type"] == "agentcore-gateway"
    trust, statements = role(built[1], "cordin-dev-consent-portal")
    assert "consent-portal/cordin-dev-user-tools-*" in json.dumps(trust["AssumeRolePolicyDocument"])
    secrets = json.dumps(statements["ClientSecrets"]["Resource"])
    assert "PortalClientSecret" in secrets
    assert "ExchangeClientSecret" not in secrets


def test_before_the_first_deploy_the_portal_callback_is_a_placeholder() -> None:
    auth, _ = stacks(replace(DEV, user_tools_gateway_id=None))
    assert client(auth, PORTAL_CLIENT_NAME)["CallbackURLs"] == [
        "https://localhost.invalid/callback"
    ]


def test_without_github_there_is_no_github_provider() -> None:
    _, template = stacks(WITHOUT_GITHUB)
    assert set(providers(template)) == {"cordin-dev-exchange", "cordin-dev-portal-idp"}
    assert "GithubCallbackUrl" not in template.to_json()["Outputs"]


def test_outputs(built: tuple[Template, Template]) -> None:
    outputs = built[1].to_json()["Outputs"]
    assert {
        "UserToolsGatewayArn",
        "ConsentPortalUrl",
        "ExchangeProviderArn",
        "ExchangeSecretArn",
        "GithubProviderArn",
        "GithubCallbackUrl",
    } <= set(outputs)
