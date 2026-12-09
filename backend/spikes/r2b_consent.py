"""R2b spike: Consent Portal + JWT-inbound Gateway + per-user GitHub token.

Run in order (each step waits for its resources):

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2b_consent.py providers   # credential providers; prints callback URL
    #  -> owner creates the GitHub OAuth App, then runs spikes/r2b_set_github_secret.py
    uv run python spikes/r2b_consent.py gateway     # gateway, GitHub target, consent portal
    uv run python spikes/r2b_consent.py harness     # adds the gateway as the harness's only tool
    uv run python spikes/r2b_consent.py status
    uv run python spikes/r2b_consent.py teardown    # R2b resources only (R2a has its own)

No secret is printed or stored: the Cognito client secret goes straight from Cognito to
AgentCore Identity; the GitHub secret is entered by the owner in their own terminal.
"""

import argparse
import json
import sys
import time
import uuid
from typing import Any

from botocore.exceptions import ClientError

from _common import REGION, account_id, session, single_instance_lock, wait_for
from r2_identity import (
    HARNESS,
    LOCAL_CALLBACK,
    POOL,
    RESULTS,
    ROLE,
    TAGS,
    control,
    find_client,
    find_harness,
    find_pool,
    idp,
    issuer,
    record,
    role_documents,
)

CONSENT_CLIENT = "cordin-consent-portal"
COGNITO_PROVIDER = "cordin-r2-cognito"
GITHUB_PROVIDER = "cordin-r2-github"
GATEWAY = "cordin-r2-gw"
GATEWAY_ROLE = "cordin-r2-gateway"
PORTAL = "cordin-r2-portal"
PORTAL_ROLE = "cordin-r2-consent-portal"
TARGET = "github"
GITHUB_SCOPES = ["read:user"]
IAM_PROPAGATION_SECONDS = 60

# Smallest useful GitHub tool: "who am I", read-only.
GITHUB_OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "GitHub (read-only profile)", "version": "1.0.0"},
    "servers": [{"url": "https://api.github.com"}],
    "paths": {
        "/user": {
            "get": {
                "operationId": "getAuthenticatedUser",
                "summary": "Get the GitHub profile of the signed-in user",
                "description": "Returns the login name and public profile of the GitHub "
                "account the current user connected.",
                "responses": {
                    "200": {
                        "description": "The user's GitHub profile",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "login": {"type": "string"},
                                        "name": {"type": "string"},
                                    },
                                }
                            }
                        },
                    }
                },
            }
        }
    },
}


# ----------------------------------------------------------------- lookups


def find_provider(name: str) -> dict[str, Any] | None:
    cp = control()
    token = None
    while True:
        page = cp.list_oauth2_credential_providers(**({"nextToken": token} if token else {}))
        for p in page.get("credentialProviders", []):
            if p["name"] == name:
                return dict(cp.get_oauth2_credential_provider(name=name))
        token = page.get("nextToken")
        if not token:
            return None


def find_gateway() -> dict[str, Any] | None:
    cp = control()
    token = None
    while True:
        page = cp.list_gateways(**({"nextToken": token} if token else {}))
        for g in page.get("items", []):
            if g["name"] == GATEWAY:
                return dict(cp.get_gateway(gatewayIdentifier=g["gatewayId"]))
        token = page.get("nextToken")
        if not token:
            return None


def find_target(gateway_id: str) -> dict[str, Any] | None:
    cp = control()
    for t in cp.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        if t["name"] == TARGET:
            return dict(cp.get_gateway_target(gatewayIdentifier=gateway_id, targetId=t["targetId"]))
    return None


def find_portal() -> dict[str, Any] | None:
    cp = control()
    token = None
    while True:
        page = cp.list_consent_portals(**({"nextToken": token} if token else {}))
        for p in page.get("consentPortals", page.get("items", [])):
            if p.get("name") == PORTAL:
                ident = p.get("consentPortalId") or p.get("consentPortalArn")
                return dict(cp.get_consent_portal(consentPortalIdentifier=ident))
        token = page.get("nextToken")
        if not token:
            return None


def require_pool() -> str:
    pool_id = find_pool(POOL)
    if pool_id is None:
        sys.exit("R2a pool missing; run r2_identity.py setup first")
    return pool_id


def add_callbacks(pool_id: str, client_id: str, urls: list[str]) -> None:
    """Add callback URLs to an app client. UpdateUserPoolClient replaces every field it
    is not given with defaults, so the full current configuration is sent back."""
    current = idp().describe_user_pool_client(UserPoolId=pool_id, ClientId=client_id)[
        "UserPoolClient"
    ]
    merged = sorted(set(current.get("CallbackURLs", [])) | set(urls))
    if merged == sorted(current.get("CallbackURLs", [])):
        return
    keep = {
        k: current[k]
        for k in (
            "ClientName",
            "RefreshTokenValidity",
            "AccessTokenValidity",
            "IdTokenValidity",
            "TokenValidityUnits",
            "ExplicitAuthFlows",
            "SupportedIdentityProviders",
            "AllowedOAuthFlows",
            "AllowedOAuthScopes",
            "AllowedOAuthFlowsUserPoolClient",
            "PreventUserExistenceErrors",
            "EnableTokenRevocation",
            "LogoutURLs",
        )
        if k in current
    }
    idp().update_user_pool_client(
        UserPoolId=pool_id, ClientId=client_id, CallbackURLs=merged, **keep
    )
    record("client_callbacks", client=current["ClientName"], callbacks=merged)


# ----------------------------------------------------------------- step 1: providers


def ensure_consent_client(pool_id: str) -> dict[str, Any]:
    if (client := find_client(pool_id, CONSENT_CLIENT)) is not None:
        return client
    client = idp().create_user_pool_client(
        UserPoolId=pool_id,
        ClientName=CONSENT_CLIENT,
        GenerateSecret=True,
        AllowedOAuthFlows=["code"],
        AllowedOAuthFlowsUserPoolClient=True,
        AllowedOAuthScopes=["openid", "email", "profile"],
        # Real callbacks are added once the portal and provider exist.
        CallbackURLs=[LOCAL_CALLBACK],
        SupportedIdentityProviders=["COGNITO"],
        ExplicitAuthFlows=["ALLOW_REFRESH_TOKEN_AUTH"],
        AccessTokenValidity=60,
        IdTokenValidity=60,
        RefreshTokenValidity=1,
        TokenValidityUnits={"AccessToken": "minutes", "IdToken": "minutes", "RefreshToken": "days"},
        PreventUserExistenceErrors="ENABLED",
        EnableTokenRevocation=True,
    )["UserPoolClient"]
    record("create_client", name=CONSENT_CLIENT, client_id=client["ClientId"])
    return dict(client)


def cmd_providers(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    consent = ensure_consent_client(pool_id)
    cp = control()

    cognito = find_provider(COGNITO_PROVIDER)
    if cognito is None:
        cognito = cp.create_oauth2_credential_provider(
            name=COGNITO_PROVIDER,
            credentialProviderVendor="CustomOauth2",
            oauth2ProviderConfigInput={
                "customOauth2ProviderConfig": {
                    "oauthDiscovery": {
                        "discoveryUrl": f"{issuer(pool_id)}/.well-known/openid-configuration"
                    },
                    "clientId": consent["ClientId"],
                    "clientSecret": consent["ClientSecret"],  # Cognito -> AgentCore, never printed
                }
            },
            tags=TAGS,
        )
        record("create_provider", name=COGNITO_PROVIDER, vendor="CustomOauth2")
    add_callbacks(pool_id, consent["ClientId"], [cognito["callbackUrl"]])

    github = find_provider(GITHUB_PROVIDER)
    if github is None:
        # Placeholders until the owner registers the GitHub OAuth App, which needs this
        # provider's callback URL first (documented order).
        github = cp.create_oauth2_credential_provider(
            name=GITHUB_PROVIDER,
            credentialProviderVendor="GithubOauth2",
            oauth2ProviderConfigInput={
                "githubOauth2ProviderConfig": {
                    "clientId": "placeholder",
                    "clientSecret": "placeholder",
                }
            },
            tags=TAGS,
        )
        record("create_provider", name=GITHUB_PROVIDER, vendor="GithubOauth2")
    print("\nGitHub OAuth App settings:")
    print("  Homepage URL:               http://localhost:8000")
    print(f"  Authorization callback URL: {github['callbackUrl']}")


# ----------------------------------------------------------------- step 2: gateway


def put_role(
    name: str, trust: dict[str, Any], policy: dict[str, Any], why: str
) -> tuple[str, bool]:
    iam = session().client("iam")
    changed = False
    try:
        role = iam.get_role(RoleName=name)["Role"]
        if role["AssumeRolePolicyDocument"] != trust:
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
            changed = True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role = iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description=why,
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]
        changed = True
    try:
        same = iam.get_role_policy(RoleName=name, PolicyName="inline")["PolicyDocument"] == policy
    except ClientError:
        same = False
    if not same:
        iam.put_role_policy(RoleName=name, PolicyName="inline", PolicyDocument=json.dumps(policy))
        changed = True
    return str(role["Arn"]), changed


def service_trust(source_arn: str) -> dict[str, Any]:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id()},
                    "ArnLike": {"aws:SourceArn": source_arn},
                },
            }
        ],
    }


def token_vault_statements(workload: str, providers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    acct = account_id()
    directory = f"arn:aws:bedrock-agentcore:{REGION}:{acct}:workload-identity-directory/default"
    vault = f"arn:aws:bedrock-agentcore:{REGION}:{acct}:token-vault/default"
    return [
        {
            "Sid": "WorkloadAccessToken",
            "Effect": "Allow",
            "Action": [
                "bedrock-agentcore:GetWorkloadAccessToken",
                "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
            ],
            "Resource": [directory, f"{directory}/workload-identity/{workload}"],
        },
        {
            "Sid": "ResourceOauth2Token",
            "Effect": "Allow",
            "Action": ["bedrock-agentcore:GetResourceOauth2Token"],
            "Resource": [
                directory,
                f"{directory}/workload-identity/{workload}",
                vault,
                *(p["credentialProviderArn"] for p in providers),
            ],
        },
        {
            "Sid": "ProviderSecrets",
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": [p["clientSecretArn"]["secretArn"] for p in providers],
        },
    ]


def cmd_gateway(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    consent = find_client(pool_id, CONSENT_CLIENT)
    cognito, github = find_provider(COGNITO_PROVIDER), find_provider(GITHUB_PROVIDER)
    if not (consent and cognito and github):
        sys.exit("run `providers` first")
    if (
        github.get("oauth2ProviderConfigOutput", {})
        .get("githubOauth2ProviderConfig", {})
        .get("clientId")
        == "placeholder"
    ):
        sys.exit("GitHub provider still has placeholder credentials; run r2b_set_github_secret.py")
    bff = find_client(pool_id, "cordin-bff")
    if bff is None:
        sys.exit("R2a bff client missing")
    acct = account_id()
    cp = control()

    gw_role, gw_changed = put_role(
        GATEWAY_ROLE,
        service_trust(f"arn:aws:bedrock-agentcore:{REGION}:{acct}:gateway/{GATEWAY}-*"),
        {"Version": "2012-10-17", "Statement": token_vault_statements(f"{GATEWAY}-*", [github])},
        "R2 spike: gateway service role (GitHub OAuth outbound only)",
    )
    portal_role, portal_changed = put_role(
        PORTAL_ROLE,
        service_trust(f"arn:aws:bedrock-agentcore:{REGION}:{acct}:consent-portal/*"),
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:GetGateway",
                        "bedrock-agentcore:GetGatewayTarget",
                        "bedrock-agentcore:ListGatewayTargets",
                    ],
                    "Resource": f"arn:aws:bedrock-agentcore:{REGION}:{acct}:gateway/*",
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:GetOauth2CredentialProvider",
                        "bedrock-agentcore:ListOauth2CredentialProviders",
                    ],
                    "Resource": [
                        cognito["credentialProviderArn"],
                        github["credentialProviderArn"],
                        f"arn:aws:bedrock-agentcore:{REGION}:{acct}:token-vault/default",
                    ],
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:CompleteResourceTokenAuth",
                        "bedrock-agentcore:GetResourceOauth2Token",
                        "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                    ],
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": "secretsmanager:GetSecretValue",
                    "Resource": [
                        cognito["clientSecretArn"]["secretArn"],
                        github["clientSecretArn"]["secretArn"],
                    ],
                },
            ],
        },
        "R2 spike: consent portal execution role",
    )
    if gw_changed or portal_changed:
        record("roles_written", wait_seconds=IAM_PROPAGATION_SECONDS)
        time.sleep(IAM_PROPAGATION_SECONDS)

    gateway = find_gateway()
    if gateway is None:
        created = cp.create_gateway(
            name=GATEWAY,
            roleArn=gw_role,
            protocolType="MCP",
            authorizerType="CUSTOM_JWT",
            authorizerConfiguration={
                "customJWTAuthorizer": {
                    "discoveryUrl": f"{issuer(pool_id)}/.well-known/openid-configuration",
                    # Which client the harness's per-user token is issued to is part of what
                    # this spike finds out; both candidates are allowed and the result recorded.
                    "allowedClients": [consent["ClientId"], bff["ClientId"]],
                }
            },
            exceptionLevel="DEBUG",  # spike only: detailed errors to see why calls fail
            tags=TAGS,
        )
        status, seconds, gateway = wait_for(
            lambda: cp.get_gateway(gatewayIdentifier=created["gatewayId"]), "gateway"
        )
        record(
            "create_gateway",
            status=status,
            seconds=seconds,
            gateway_id=created["gatewayId"],
            failure=gateway.get("statusReasons"),
        )
    gateway_id = gateway["gatewayId"]

    portal = find_portal()
    if portal is None:
        made = cp.create_consent_portal(
            name=PORTAL,
            executionRoleArn=portal_role,
            idpConfig={
                "credentialProviderArn": cognito["credentialProviderArn"],
                "scopes": ["openid", "email", "profile"],
            },
            sources=[{"identifier": gateway_id, "type": "agentcore-gateway"}],
            tags=TAGS,
        )
        ident = made.get("consentPortalId") or made["consentPortalArn"]
        status, seconds, portal = wait_for(
            lambda: cp.get_consent_portal(consentPortalIdentifier=ident), "consent portal"
        )
        record("create_portal", status=status, seconds=seconds, failure=portal.get("statusReason"))
    portal_url = str(portal["portalUrl"]).rstrip("/")
    add_callbacks(pool_id, consent["ClientId"], [f"{portal_url}/callback"])

    if find_target(gateway_id) is None:
        target = cp.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=TARGET,
            description="GitHub (read-only): who am I",
            targetConfiguration={
                "mcp": {"openApiSchema": {"inlinePayload": json.dumps(GITHUB_OPENAPI)}}
            },
            credentialProviderConfigurations=[
                {
                    "credentialProviderType": "OAUTH",
                    "credentialProvider": {
                        "oauthCredentialProvider": {
                            "providerArn": github["credentialProviderArn"],
                            "scopes": GITHUB_SCOPES,
                            "grantType": "AUTHORIZATION_CODE",
                            "defaultReturnUrl": f"{portal_url}/connect/callback",
                        }
                    },
                }
            ],
        )
        status, seconds, final = wait_for(
            lambda: cp.get_gateway_target(
                gatewayIdentifier=gateway_id, targetId=target["targetId"]
            ),
            "gateway target",
        )
        record("create_target", status=status, seconds=seconds, failure=final.get("statusReasons"))
    record("gateway_ready", gateway_url=gateway.get("gatewayUrl"), portal_url=portal_url)
    print(f"\nConsent Portal: {portal_url}")


# ----------------------------------------------------------------- step 3: harness tool


def cmd_harness(_: argparse.Namespace) -> None:
    gateway, portal = find_gateway(), find_portal()
    cognito = find_provider(COGNITO_PROVIDER)
    harness = find_harness()
    if not (gateway and portal and cognito and harness):
        sys.exit("run `gateway` first (and R2a setup)")
    portal_url = str(portal["portalUrl"]).rstrip("/")

    # Execution role: R2a permissions plus the token-vault access the harness needs to get
    # a per-user Cognito token for the gateway.
    _trust, base = role_documents()
    base["Statement"] += token_vault_statements(f"harness_{HARNESS}-*", [cognito])
    iam = session().client("iam")
    iam.put_role_policy(
        RoleName=ROLE, PolicyName="harness-execution", PolicyDocument=json.dumps(base)
    )
    record("execution_role_updated", wait_seconds=IAM_PROPAGATION_SECONDS)
    time.sleep(IAM_PROPAGATION_SECONDS)

    cp = control()
    cp.update_harness(
        harnessId=harness["harnessId"],
        tools=[
            {
                "type": "agentcore_gateway",
                "name": "work",
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": gateway["gatewayArn"],
                        "outboundAuth": {
                            "oauth": {
                                "providerArn": cognito["credentialProviderArn"],
                                "scopes": ["openid", "email", "profile"],
                                "grantType": "AUTHORIZATION_CODE",
                                "defaultReturnUrl": f"{portal_url}/connect/callback",
                            }
                        },
                    }
                },
            }
        ],
        allowedTools=["@work"],
        systemPrompt=[
            {
                "text": (
                    "You help users with their GitHub account. When asked who they are on GitHub, "
                    "call the GitHub tool and report the login it returns. If a tool returns an "
                    "authorization link, show it exactly and say the user must connect GitHub."
                )
            }
        ],
    )
    status, seconds, final = wait_for(
        lambda: cp.get_harness(harnessId=harness["harnessId"])["harness"], "update harness"
    )
    record(
        "harness_gateway_tool", status=status, seconds=seconds, failure=final.get("failureReason")
    )
    allow_return_url(portal_url)


def allow_return_url(portal_url: str) -> None:
    """Register the portal's consent callback on the harness's workload identity.

    AgentCore Identity only accepts OAuth return URLs listed on the calling workload
    identity (session-binding docs). AgentCore creates the harness's identity with an
    empty list; without the entry the gateway tool fails to load (R2b finding).
    """
    cp = control()
    url = f"{portal_url}/connect/callback"
    token = None
    while True:
        page = cp.list_workload_identities(**({"nextToken": token} if token else {}))
        for w in page.get("workloadIdentities", []):
            if not w["name"].startswith(f"harness_{HARNESS}-"):
                continue
            detail = cp.get_workload_identity(name=w["name"])
            current = detail.get("allowedResourceOauth2ReturnUrls") or []
            if url not in current:
                cp.update_workload_identity(
                    name=w["name"], allowedResourceOauth2ReturnUrls=[*current, url]
                )
                record("workload_return_url", workload=w["name"], url=url)
        token = page.get("nextToken")
        if not token:
            return


def cmd_allow_return_url(_: argparse.Namespace) -> None:
    portal = find_portal()
    if portal is None:
        sys.exit("run `gateway` first")
    allow_return_url(str(portal["portalUrl"]).rstrip("/"))


# ----------------------------------------------------------------- status / teardown


def cmd_status(_: argparse.Namespace) -> None:
    g, p = find_gateway(), find_portal()
    print(
        json.dumps(
            {
                "cognito_provider": bool(find_provider(COGNITO_PROVIDER)),
                "github_provider": bool(find_provider(GITHUB_PROVIDER)),
                "gateway": g.get("status") if g else None,
                "portal": {"status": p.get("status"), "url": p.get("portalUrl")} if p else None,
            },
            indent=2,
        )
    )


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    if (p := find_portal()) is not None:
        cp.delete_consent_portal(
            consentPortalIdentifier=p.get("consentPortalId") or p["consentPortalArn"]
        )
        record("delete_portal")
    if (g := find_gateway()) is not None:
        for t in cp.list_gateway_targets(gatewayIdentifier=g["gatewayId"]).get("items", []):
            cp.delete_gateway_target(gatewayIdentifier=g["gatewayId"], targetId=t["targetId"])
        while cp.list_gateway_targets(gatewayIdentifier=g["gatewayId"]).get("items"):
            time.sleep(5)
        cp.delete_gateway(gatewayIdentifier=g["gatewayId"])
        record("delete_gateway")
    for name in (GITHUB_PROVIDER, COGNITO_PROVIDER):
        if find_provider(name) is not None:
            cp.delete_oauth2_credential_provider(name=name)
            record("delete_provider", name=name)
    iam = session().client("iam")
    for role in (GATEWAY_ROLE, PORTAL_ROLE):
        try:
            iam.delete_role_policy(RoleName=role, PolicyName="inline")
            iam.delete_role(RoleName=role)
            record("delete_role", name=role)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
    if (pool_id := find_pool(POOL)) and (c := find_client(pool_id, CONSENT_CLIENT)):
        idp().delete_user_pool_client(UserPoolId=pool_id, ClientId=c["ClientId"])
        record("delete_client", name=CONSENT_CLIENT)


def cmd_test_unconnected(_: argparse.Namespace) -> None:
    """Test user A never connected GitHub: the agent must not get anyone's GitHub token."""
    from r2_bff_login import ask_with_trace
    from r2_identity import BFF_CLIENT, USERS, ensure_user, sign_in

    pool_id = require_pool()
    bff = find_client(pool_id, BFF_CLIENT)
    if bff is None:
        sys.exit("bff client missing")
    password = ensure_user(pool_id, USERS[0])
    token = sign_in(pool_id, bff, USERS[0], password)["access"]
    trace = ask_with_trace(token, f"r2b-{uuid.uuid4()}", "Who am I on GitHub? Use the GitHub tool.")
    record("unconnected_user_github_question", user=USERS[0], **trace)


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (
        ("providers", cmd_providers),
        ("gateway", cmd_gateway),
        ("harness", cmd_harness),
        ("status", cmd_status),
        ("test-unconnected", cmd_test_unconnected),
        ("allow-return-url", cmd_allow_return_url),
        ("teardown", cmd_teardown),
    ):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
