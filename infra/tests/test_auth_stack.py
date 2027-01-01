"""AuthStack template tests. Each pins a setting that ADR-0003 or an R2 finding depends on.

Synthesis only: no AWS credentials or calls.
"""

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from app import build_app
from cordin_infra.auth_stack import (
    BFF_CLIENT_NAME,
    GATEWAY_RESOURCE_SERVER,
    AuthStack,
)
from cordin_infra.config import DEV, REGION
from cordin_infra.hosting_stack import WEB_ADAPTER_LAYER
from tests.package import stand_in_package, stand_in_site


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App()
    stack = AuthStack(app, "test-auth", stage=DEV, env=cdk.Environment(region=REGION))
    return Template.from_stack(stack)


def only(template: Template, resource_type: str) -> dict[str, Any]:
    found = template.find_resources(resource_type)
    assert len(found) == 1, f"expected one {resource_type}, found {len(found)}"
    props: dict[str, Any] = next(iter(found.values()))["Properties"]
    return props


def named(template: Template, resource_type: str, key: str, value: str) -> dict[str, Any]:
    found = [
        r
        for r in template.find_resources(resource_type).values()
        if r["Properties"].get(key) == value
    ]
    assert len(found) == 1, f"expected one {resource_type} with {key}={value}"
    return dict(found[0])


def client_of(template: Template, name: str = BFF_CLIENT_NAME) -> dict[str, Any]:
    props: dict[str, Any] = named(template, "AWS::Cognito::UserPoolClient", "ClientName", name)[
        "Properties"
    ]
    return props


# ----------------------------------------------------------------- user pool


def test_pool_is_essentials_with_email_sign_in(template: Template) -> None:
    pool = only(template, "AWS::Cognito::UserPool")
    assert pool["UserPoolTier"] == "ESSENTIALS"  # token exchange needs it (R2b F10)
    assert pool["UsernameAttributes"] == ["email"]
    assert pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is False
    assert pool["AutoVerifiedAttributes"] == ["email"]


def test_email_attribute_is_not_required(template: Template) -> None:
    """R2c F19: a required attribute must be mapped from every federated provider, and
    mapping a provider's email onto `email` lets a linked sign-in rename the account.
    Cognito cannot change this after the pool exists."""
    pool = only(template, "AWS::Cognito::UserPool")
    email = next(a for a in pool["Schema"] if a["Name"] == "email")
    assert email["Required"] is False


def test_password_policy_and_recovery(template: Template) -> None:
    pool = only(template, "AWS::Cognito::UserPool")
    policy = pool["Policies"]["PasswordPolicy"]
    assert policy["MinimumLength"] >= 12
    assert all(
        policy[k]
        for k in ("RequireLowercase", "RequireUppercase", "RequireNumbers", "RequireSymbols")
    )
    assert pool["AccountRecoverySetting"]["RecoveryMechanisms"] == [
        {"Name": "verified_email", "Priority": 1}
    ]
    assert pool["MfaConfiguration"] == "OPTIONAL"
    assert pool["EnabledMfas"] == ["SOFTWARE_TOKEN_MFA"]  # no SMS: no SNS cost or role


def test_pool_has_no_custom_auth_challenge_triggers(template: Template) -> None:
    """The BFF client allows only ALLOW_CUSTOM_AUTH, which is inert without these
    triggers. Adding them would open an API sign-in path on that client."""
    pool = only(template, "AWS::Cognito::UserPool")
    triggers = pool.get("LambdaConfig", {})
    for name in ("DefineAuthChallenge", "CreateAuthChallenge", "VerifyAuthChallengeResponse"):
        assert name not in triggers


def test_domain_uses_managed_login(template: Template) -> None:
    domain = only(template, "AWS::Cognito::UserPoolDomain")
    assert domain["ManagedLoginVersion"] == 2  # token exchange at /oauth2/token needs v2


def test_gateway_scope_exists(template: Template) -> None:
    server = named(
        template, "AWS::Cognito::UserPoolResourceServer", "Identifier", GATEWAY_RESOURCE_SERVER
    )["Properties"]
    assert server["Identifier"] == GATEWAY_RESOURCE_SERVER
    assert [s["ScopeName"] for s in server["Scopes"]] == ["invoke"]


# ----------------------------------------------------------------- BFF client


def test_bff_client_is_confidential_code_flow_only(template: Template) -> None:
    client = client_of(template)
    assert client["GenerateSecret"] is True
    assert client["AllowedOAuthFlows"] == ["code"]
    assert client["AllowedOAuthFlowsUserPoolClient"] is True
    # No password, SRP or choice-based sign-in APIs: passwords only reach Cognito's pages.
    # An empty or omitted list means Cognito's defaults, which include SRP.
    assert client["ExplicitAuthFlows"] == ["ALLOW_CUSTOM_AUTH"]
    assert client["SupportedIdentityProviders"] == ["COGNITO", "Google"]
    assert client["PreventUserExistenceErrors"] == "ENABLED"


def test_bff_client_requests_gateway_scope(template: Template) -> None:
    client = client_of(template)
    scopes = client["AllowedOAuthScopes"]
    assert {"openid", "email", "profile"} <= {s for s in scopes if isinstance(s, str)}
    joined = [s for s in scopes if not isinstance(s, str)]
    assert len(joined) == 1
    assert "/invoke" in json.dumps(joined[0])  # <resource server id>/invoke (R2b F11)


def test_bff_tokens_are_short_lived_revocable_and_rotated(template: Template) -> None:
    client = client_of(template)
    assert client["TokenValidityUnits"]["AccessToken"] == "minutes"
    assert client["AccessTokenValidity"] == 15
    assert client["IdTokenValidity"] == 15
    assert client["EnableTokenRevocation"] is True
    assert client["RefreshTokenRotation"] == {"Feature": "ENABLED", "RetryGracePeriodSeconds": 30}
    # Cognito rejects this flow on clients with rotation (first deploy failed on it).
    assert "ALLOW_REFRESH_TOKEN_AUTH" not in client["ExplicitAuthFlows"]


def test_bff_client_writes_only_sign_up_and_mapped_attributes(template: Template) -> None:
    """No email_verified, no other custom attribute. custom:google_email is writable only
    because Cognito writes IdP-mapped attributes through the client (Task 5c)."""
    client = client_of(template)
    assert sorted(client["WriteAttributes"]) == ["custom:google_email", "email", "name"]


def test_callbacks_are_the_configured_ones(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Cognito::UserPoolClient",
        {
            "CallbackURLs": list(DEV.callback_urls),
            "LogoutURLs": list(DEV.logout_urls),
        },
    )


def test_bff_client_has_a_login_page_style(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Cognito::ManagedLoginBranding",
        {"ClientId": Match.any_value(), "UseCognitoProvidedValues": True},
    )


def test_outputs_never_include_the_client_secret(template: Template) -> None:
    outputs = json.dumps(template.to_json().get("Outputs", {}))
    assert "ClientSecret" not in outputs


# ----------------------------------------------------------------- whole app


def test_app_synthesizes_with_no_unacknowledged_security_findings(tmp_path: Path) -> None:
    app = build_app({"lambda_package": stand_in_package(), "web_site": stand_in_site()})
    assembly = app.synth()
    report = json.loads((Path(assembly.directory) / "validation-report.json").read_text())
    violations = [v for r in report["pluginReports"] for v in r["violations"]]
    assert violations == [], [v["ruleName"] for v in violations]


def test_template_names_no_aws_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CDK_DEFAULT_ACCOUNT", raising=False)
    assembly = build_app(
        {"lambda_package": stand_in_package(), "web_site": stand_in_site()}
    ).synth()
    for path in Path(assembly.directory).glob("*.template.json"):
        # AWS's own account, which publishes the Lambda Web Adapter layer, is not ours.
        text = path.read_text().replace(WEB_ADAPTER_LAYER, "")
        assert not re.search(r"\b\d{12}\b", text), path.name


# ----------------------------------------------------------------- Google (Task 5c)


def test_google_email_never_maps_onto_email(template: Template) -> None:
    """R2c F19: a linked sign-in would otherwise rename the local account."""
    idp = only(template, "AWS::Cognito::UserPoolIdentityProvider")
    assert idp["ProviderType"] == "Google"
    assert idp["AttributeMapping"] == {"custom:google_email": "email"}
    assert idp["ProviderDetails"]["authorize_scopes"] == "openid email profile"


def test_google_secret_is_a_deploy_time_reference(template: Template) -> None:
    idp = only(template, "AWS::Cognito::UserPoolIdentityProvider")
    for key in ("client_id", "client_secret"):
        value = idp["ProviderDetails"][key]
        assert (
            value == f"{{{{resolve:secretsmanager:{DEV.google_secret_name}:SecretString:{key}::}}}}"
        )


def test_google_email_attribute_is_mutable_and_client_writable(template: Template) -> None:
    pool = only(template, "AWS::Cognito::UserPool")
    attribute = next(a for a in pool["Schema"] if a["Name"] == "google_email")
    assert attribute["Mutable"] is True  # Cognito rewrites it at each Google sign-in
    client = client_of(template)
    assert "custom:google_email" in client["WriteAttributes"]
    assert "custom:google_email" in client["ReadAttributes"]


def test_client_offers_google_after_the_provider_exists(template: Template) -> None:
    client = named(template, "AWS::Cognito::UserPoolClient", "ClientName", BFF_CLIENT_NAME)
    assert client["Properties"]["SupportedIdentityProviders"] == ["COGNITO", "Google"]
    providers = template.find_resources("AWS::Cognito::UserPoolIdentityProvider")
    assert set(providers) <= set(client["DependsOn"])


def test_no_provider_maps_any_attribute_onto_email(template: Template) -> None:
    for resource in template.find_resources("AWS::Cognito::UserPoolIdentityProvider").values():
        assert "email" not in resource["Properties"].get("AttributeMapping", {})


# ----------------------------------------------------------------- workspace claim (Task 15)


def test_there_is_no_machine_client(template: Template) -> None:
    """Every client is for a signed-in user or the token exchange: no credential of
    the pool alone reaches a harness."""
    clients = template.find_resources("AWS::Cognito::UserPoolClient").values()
    names = {c["Properties"]["ClientName"] for c in clients}
    assert names == {BFF_CLIENT_NAME, "cordin-exchange", "cordin-consent-portal"}
    assert "cordin-runtime" not in json.dumps(template.to_json())


def test_the_pool_adds_the_workspace_claim_to_access_tokens(template: Template) -> None:
    pool = only(template, "AWS::Cognito::UserPool")
    config = pool["LambdaConfig"]["PreTokenGenerationConfig"]
    assert config["LambdaVersion"] == "V2_0"
    function = named(template, "AWS::Lambda::Function", "FunctionName", "cordin-dev-pre-token")
    assert function["Properties"]["Timeout"] == 5
    assert_cognito_may_call(template)


def assert_cognito_may_call(template: Template) -> None:
    permissions = template.find_resources("AWS::Lambda::Permission").values()
    assert len(permissions) == 2  # one for each trigger
    for permission in permissions:
        assert permission["Properties"]["Principal"] == "cognito-idp.amazonaws.com"
        assert "UserPool" in json.dumps(permission["Properties"]["SourceArn"])


def test_only_invited_emails_get_an_account(template: Template) -> None:
    pool = only(template, "AWS::Cognito::UserPool")
    assert "PreSignUp" in pool["LambdaConfig"]
    function = named(template, "AWS::Lambda::Function", "FunctionName", "cordin-dev-pre-signup")
    assert function["Properties"]["Environment"]["Variables"] == {
        "ALLOWLIST_PARAMETER": "/cordin/dev/signup-allowlist"
    }
    statements = [
        s
        for p in template.find_resources("AWS::IAM::Policy").values()
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if s.get("Sid") == "InviteList"
    ]
    assert [s["Action"] for s in statements] == ["ssm:GetParameter"]
    assert "parameter/cordin/dev/signup-allowlist" in json.dumps(statements[0]["Resource"])


def test_stage_without_google_has_no_provider() -> None:
    app = cdk.App()
    stage = replace(DEV, google_secret_name=None)
    stack = AuthStack(app, "no-google", stage=stage, env=cdk.Environment(region=REGION))
    t = Template.from_stack(stack)
    t.resource_count_is("AWS::Cognito::UserPoolIdentityProvider", 0)
    t.has_resource_properties(
        "AWS::Cognito::UserPoolClient", {"SupportedIdentityProviders": ["COGNITO"]}
    )
