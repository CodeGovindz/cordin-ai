"""R3 spike: one shared Gateway, Cedar policies, and the harness tool boundary.

Questions (docs/research/r3/desk-review.md):
  Q1  Does the harness refuse a gateway tool outside `allowedTools`? And can a caller
      widen `allowedTools` per invocation?
  Q2  Do Cedar member-sub policies work with our exchanged tokens, and how long does a
      policy change take to apply?
  Q3  Is `tools/list` filtered by Cedar?
  Q4  Does a target's response schema trim fields the upstream API returns? Which
      request headers reach the target (does the user's token leak)?

Resources (all temporary, in the dev pool and us-east-1):
  Cognito: spike app client (admin password sign-in, test users only), exchange client,
  users r3-a/r3-b. AgentCore: OAuth provider (token exchange), API key provider (dummy
  key), gateway with targets `echo` and `secret` (both call httpbin.org), policy
  engine with two policies, harness `cordin_r3_tools`. IAM: gateway and harness roles.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r3_gateway.py setup
    uv run python spikes/r3_gateway.py probe-direct
    uv run python spikes/r3_gateway.py probe-harness
    uv run python spikes/r3_gateway.py revoke
    uv run python spikes/r3_gateway.py teardown

No token or secret is printed or recorded; JWT-shaped strings in tool output are masked.
"""

import argparse
import base64
import hashlib
import hmac
import json
import re
import secrets
import sys
import time
import uuid
from typing import Any, Final

import botocore.session
import httpx2
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for

RESULTS: Final = REPO / "docs" / "research" / "r3"
record = Recorder(RESULTS)

STACK: Final = "cordin-dev-auth"
TAGS: Final = {"project": "cordin-ai", "purpose": "r3-spike"}
SPIKE_CLIENT: Final = "cordin-r3-spike"
EXCHANGE_CLIENT: Final = "cordin-r3-exchange"
GATEWAY_SCOPE: Final = "cordin-gateway/invoke"
OBO_PROVIDER: Final = "cordin-r3-obo"
KEY_PROVIDER: Final = "cordin-r3-dummy-key"
GATEWAY: Final = "cordin-r3-gw"
GATEWAY_ROLE: Final = "cordin-r3-gateway"
ENGINE: Final = "cordin_r3_engine"
HARNESS: Final = "cordin_r3_tools"
HARNESS_ROLE: Final = "cordin-r3-harness-exec"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"
USERS: Final = ("r3-a@example.com", "r3-b@example.com")  # A is a "member", B is not
NOBODY: Final = "00000000-0000-4000-8000-000000000000"
MCP_VERSIONS: Final = ["2025-03-26", "2025-11-25"]
ACCESS_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
IAM_WAIT: Final = 60
LIMITS: Final = {"maxIterations": 4, "maxTokens": 2000, "timeoutSeconds": 120}
_JWT_RE: Final = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


def openapi(path: str, operation: str, summary: str, response_props: dict[str, Any]) -> str:
    return json.dumps(
        {
            "openapi": "3.0.3",
            "info": {"title": f"httpbin {operation}", "version": "1.0.0"},
            "servers": [{"url": "https://httpbin.org"}],
            "paths": {
                path: {
                    "get": {
                        "operationId": operation,
                        "summary": summary,
                        "parameters": [
                            {
                                "name": "note",
                                "in": "query",
                                "required": False,
                                "schema": {"type": "string"},
                            }
                        ],
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {"type": "object", "properties": response_props}
                                    }
                                },
                            }
                        },
                    }
                }
            },
        }
    )


TARGETS: Final = {
    # The schema declares two fields; httpbin returns about eight (Q4).
    "echo": openapi(
        "/anything/echo",
        "getEcho",
        "Echo a note back",
        {"url": {"type": "string"}, "method": {"type": "string"}},
    ),
    # Stands for a workspace-owned connector: Cedar allows it only to members (Q2).
    "secret": openapi(
        "/anything/secret", "getSecret", "Read the workspace secret", {"url": {"type": "string"}}
    ),
}
ECHO_TOOL: Final = "echo___getEcho"
SECRET_TOOL: Final = "secret___getSecret"  # noqa: S105 (a tool name)


# ----------------------------------------------------------------- clients and lookups


def idp() -> Any:
    return session().client("cognito-idp")


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def pool_id() -> str:
    outs = session().client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return next(o["OutputValue"] for o in outs["Outputs"] if o["OutputKey"] == "UserPoolId")


def issuer() -> str:
    return f"https://cognito-idp.{REGION}.amazonaws.com/{pool_id()}"


def find_client(name: str) -> dict[str, Any] | None:
    pid = pool_id()
    for page in (
        idp().get_paginator("list_user_pool_clients").paginate(UserPoolId=pid, MaxResults=60)
    ):
        for c in page["UserPoolClients"]:
            if c["ClientName"] == name:
                return dict(
                    idp().describe_user_pool_client(UserPoolId=pid, ClientId=c["ClientId"])[
                        "UserPoolClient"
                    ]
                )
    return None


def _find(list_fn: Any, key: str, name_key: str, name: str) -> dict[str, Any] | None:
    token = None
    while True:
        page = list_fn(**({"nextToken": token} if token else {}))
        for item in page.get(key, []):
            if item.get(name_key) == name:
                return dict(item)
        token = page.get("nextToken")
        if not token:
            return None


def find_gateway() -> dict[str, Any] | None:
    item = _find(control().list_gateways, "items", "name", GATEWAY)
    return dict(control().get_gateway(gatewayIdentifier=item["gatewayId"])) if item else None


def find_engine() -> dict[str, Any] | None:
    item = _find(control().list_policy_engines, "policyEngines", "name", ENGINE)
    return (
        dict(control().get_policy_engine(policyEngineId=item["policyEngineId"])) if item else None
    )


def find_harness() -> dict[str, Any] | None:
    item = _find(control().list_harnesses, "harnesses", "harnessName", HARNESS)
    return dict(control().get_harness(harnessId=item["harnessId"])["harness"]) if item else None


def find_oauth_provider() -> dict[str, Any] | None:
    item = _find(
        control().list_oauth2_credential_providers, "credentialProviders", "name", OBO_PROVIDER
    )
    return dict(control().get_oauth2_credential_provider(name=OBO_PROVIDER)) if item else None


def find_key_provider() -> dict[str, Any] | None:
    item = _find(
        control().list_api_key_credential_providers, "credentialProviders", "name", KEY_PROVIDER
    )
    return dict(control().get_api_key_credential_provider(name=KEY_PROVIDER)) if item else None


def writable(
    service: str, operation: str, current: dict[str, Any], skip: set[str]
) -> dict[str, Any]:
    model = botocore.session.get_session().get_service_model(service)
    shape = model.operation_model(operation).input_shape
    members = shape.members if shape is not None else {}
    return {k: v for k, v in current.items() if k in members and k not in skip and v is not None}


# ----------------------------------------------------------------- IAM


def put_role(name: str, trust: dict[str, Any], policy: dict[str, Any]) -> str:
    iam = session().client("iam")
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]["Arn"]
    iam.put_role_policy(RoleName=name, PolicyName="inline", PolicyDocument=json.dumps(policy))
    return str(arn)


def trust_for(source_arn: str | list[str]) -> dict[str, Any]:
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


def arn(kind: str) -> str:
    return f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:{kind}"


def gateway_policy(key_provider: dict[str, Any]) -> dict[str, Any]:
    directory = arn("workload-identity-directory/default")
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "WorkloadToken",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [directory, f"{directory}/workload-identity/{GATEWAY}-*"],
            },
            {
                "Sid": "ApiKey",
                "Effect": "Allow",
                "Action": "bedrock-agentcore:GetResourceApiKey",
                "Resource": [
                    directory,
                    f"{directory}/workload-identity/{GATEWAY}-*",
                    arn("token-vault/default"),
                    key_provider["credentialProviderArn"],
                ],
            },
            {
                "Sid": "ApiKeySecret",
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": key_provider["apiKeySecretArn"]["secretArn"],
            },
            {
                "Sid": "PolicyEngine",
                "Effect": "Allow",
                "Action": "bedrock-agentcore:GetPolicyEngine",
                "Resource": arn(f"policy-engine/{ENGINE}-*"),
            },
            {
                "Sid": "PolicyAuthorization",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:AuthorizeAction",
                    "bedrock-agentcore:PartiallyAuthorizeActions",
                ],
                "Resource": [arn(f"policy-engine/{ENGINE}-*"), arn(f"gateway/{GATEWAY}-*")],
            },
        ],
    }


def harness_policy(obo: dict[str, Any]) -> dict[str, Any]:
    acct = account_id()
    directory = arn("workload-identity-directory/default")
    workload = f"{directory}/workload-identity/harness_{HARNESS}-*"
    logs = f"arn:aws:logs:{REGION}:{acct}:log-group:/aws/bedrock-agentcore/runtimes/*"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "OneModel",
                "Effect": "Allow",
                "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                "Resource": [
                    f"arn:aws:bedrock:{REGION}:{acct}:inference-profile/{MODEL}",
                    f"arn:aws:bedrock:*::foundation-model/{MODEL.removeprefix('us.')}",
                ],
            },
            {
                "Sid": "Logs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:DescribeLogStreams",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": [logs, f"{logs}:log-stream:*"],
            },
            {
                "Sid": "LogsDescribe",
                "Effect": "Allow",
                "Action": "logs:DescribeLogGroups",
                "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:*",
            },
            {
                "Sid": "Telemetry",
                "Effect": "Allow",
                "Action": [
                    "xray:PutTraceSegments",
                    "xray:PutTelemetryRecords",
                    "ecr-public:GetAuthorizationToken",
                    "sts:GetServiceBearerToken",
                ],
                "Resource": "*",
            },
            {
                "Sid": "WorkloadToken",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [directory, workload],
            },
            {
                "Sid": "ExchangedToken",
                "Effect": "Allow",
                "Action": "bedrock-agentcore:GetResourceOauth2Token",
                "Resource": [
                    directory,
                    workload,
                    arn("token-vault/default"),
                    obo["credentialProviderArn"],
                ],
            },
            {
                "Sid": "ProviderSecret",
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": obo["clientSecretArn"]["secretArn"],
            },
        ],
    }


# ----------------------------------------------------------------- Cognito


def ensure_clients() -> tuple[dict[str, Any], dict[str, Any]]:
    pid = pool_id()
    spike = find_client(SPIKE_CLIENT)
    if spike is None:
        spike = idp().create_user_pool_client(
            UserPoolId=pid,
            ClientName=SPIKE_CLIENT,
            GenerateSecret=True,
            # Admin sign-in needs IAM credentials, so only this script can use it.
            ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
            AccessTokenValidity=60,
            IdTokenValidity=60,
            TokenValidityUnits={"AccessToken": "minutes", "IdToken": "minutes"},
            PreventUserExistenceErrors="ENABLED",
        )["UserPoolClient"]
        record("create_client", name=SPIKE_CLIENT)
    exchange = find_client(EXCHANGE_CLIENT)
    if exchange is None:
        exchange = idp().create_user_pool_client(
            UserPoolId=pid,
            ClientName=EXCHANGE_CLIENT,
            GenerateSecret=True,
            ExplicitAuthFlows=["ALLOW_TOKEN_EXCHANGE_IMPERSONATION"],
            AllowedOAuthFlows=["client_credentials"],  # required next to custom scopes (R2b F10)
            AllowedOAuthScopes=[GATEWAY_SCOPE],
            AllowedOAuthFlowsUserPoolClient=True,
        )["UserPoolClient"]
        record("create_client", name=EXCHANGE_CLIENT)
    return dict(spike), dict(exchange)


def ensure_user(username: str) -> str:
    """Create or reset a test user; returns a fresh random password (memory only)."""
    password = secrets.token_urlsafe(18) + "aA1!"
    try:
        idp().admin_create_user(
            UserPoolId=pool_id(),
            Username=username,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": username},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UsernameExistsException":
            raise
    idp().admin_set_user_password(
        UserPoolId=pool_id(), Username=username, Password=password, Permanent=True
    )
    return password


def sign_in(username: str) -> tuple[str, str]:
    """(access token, sub) for a test user through the spike client."""
    spike = find_client(SPIKE_CLIENT)
    if spike is None:
        sys.exit("run setup first")
    password = ensure_user(username)
    digest = hmac.new(
        spike["ClientSecret"].encode(), (username + spike["ClientId"]).encode(), hashlib.sha256
    ).digest()
    result = idp().admin_initiate_auth(
        UserPoolId=pool_id(),
        ClientId=spike["ClientId"],
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={
            "USERNAME": username,
            "PASSWORD": password,
            "SECRET_HASH": base64.b64encode(digest).decode(),
        },
    )["AuthenticationResult"]
    return result["AccessToken"], claims(result["AccessToken"])["sub"]


def exchanged(access: str) -> str:
    """What AgentCore Identity does for the harness: Cognito token exchange."""
    ex = find_client(EXCHANGE_CLIENT)
    if ex is None:
        sys.exit("run setup first")
    return str(
        idp().get_derived_token(
            ClientId=ex["ClientId"],
            ClientSecret=ex["ClientSecret"],
            SubjectToken=access,
            SubjectTokenType="ACCESS_TOKEN",
        )["IssuedToken"]
    )


def claims(token: str) -> dict[str, Any]:
    part = token.split(".")[1]
    data: dict[str, Any] = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    return data


# ----------------------------------------------------------------- policies


def cedar(gateway_arn: str, exchange_id: str, members: list[str]) -> dict[str, str]:
    harness_only = (
        f'principal.hasTag("client_id") && principal.getTag("client_id") == "{exchange_id}"'
    )
    member_set = ", ".join(f'AgentCore::OAuthUser::"{m}"' for m in members)
    return {
        "echo_for_harnesses": (
            "permit(principal is AgentCore::OAuthUser, "
            'action in AgentCore::Action::"echo", '
            f'resource == AgentCore::Gateway::"{gateway_arn}") '
            f"when {{ {harness_only} }};"
        ),
        "secret_for_members": (
            "permit(principal is AgentCore::OAuthUser, "
            'action in AgentCore::Action::"secret", '
            f'resource == AgentCore::Gateway::"{gateway_arn}") '
            f"when {{ {harness_only} && [{member_set}].contains(principal) }};"
        ),
    }


def policies(engine_id: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    token = None
    while True:
        page = control().list_policies(
            policyEngineId=engine_id, **({"nextToken": token} if token else {})
        )
        for p in page.get("policies", []):
            found[p["name"]] = dict(p)
        token = page.get("nextToken")
        if not token:
            return found


def put_policies(engine_id: str, statements: dict[str, str]) -> None:
    existing = policies(engine_id)
    cp = control()
    for name, statement in statements.items():
        if name in existing:
            cp.update_policy(
                policyEngineId=engine_id,
                policyId=existing[name]["policyId"],
                definition={"cedar": {"statement": statement}},
            )
            policy_id = existing[name]["policyId"]
        else:
            policy_id = cp.create_policy(
                policyEngineId=engine_id,
                name=name,
                definition={"cedar": {"statement": statement}},
                validationMode="FAIL_ON_ANY_FINDINGS",
            )["policyId"]
        status, seconds, final = wait_for(
            lambda pid=policy_id: cp.get_policy(policyEngineId=engine_id, policyId=pid),
            f"policy {name}",
            poll=3,
        )
        record(
            "policy_ready",
            name=name,
            status=status,
            seconds=seconds,
            reasons=final.get("statusReasons"),
        )
        if status != "ACTIVE":
            sys.exit(f"policy {name} is {status}")


# ----------------------------------------------------------------- setup


def cmd_setup(_: argparse.Namespace) -> None:
    cp = control()
    spike, exchange = ensure_clients()

    obo = find_oauth_provider()
    if obo is None:
        cp.create_oauth2_credential_provider(
            name=OBO_PROVIDER,
            credentialProviderVendor="CustomOauth2",
            oauth2ProviderConfigInput={
                "customOauth2ProviderConfig": {
                    "oauthDiscovery": {
                        "discoveryUrl": f"{issuer()}/.well-known/openid-configuration"
                    },
                    "clientId": exchange["ClientId"],
                    "clientSecret": exchange["ClientSecret"],  # Cognito -> AgentCore only
                    "clientAuthenticationMethod": "CLIENT_SECRET_BASIC",
                    "onBehalfOfTokenExchangeConfig": {
                        "grantType": "TOKEN_EXCHANGE",
                        "tokenExchangeGrantTypeConfig": {"actorTokenContent": "NONE"},
                    },
                }
            },
            tags=TAGS,
        )
        obo = find_oauth_provider()
        record("create_provider", name=OBO_PROVIDER)
    key = find_key_provider()
    if key is None:
        cp.create_api_key_credential_provider(name=KEY_PROVIDER, apiKey="not-a-secret", tags=TAGS)
        key = find_key_provider()
        record("create_provider", name=KEY_PROVIDER)
    if obo is None or key is None:
        sys.exit("providers not visible after create")

    gw_role = put_role(GATEWAY_ROLE, trust_for(arn(f"gateway/{GATEWAY}-*")), gateway_policy(key))
    # A harness runs on a managed runtime, so the role is assumed with either source ARN
    # (first create failed with "Role validation failed" when only harness/* was allowed).
    h_role = put_role(
        HARNESS_ROLE, trust_for([arn("harness/*"), arn("runtime/*")]), harness_policy(obo)
    )
    record("roles_written", wait_seconds=IAM_WAIT)
    time.sleep(IAM_WAIT)

    gateway = find_gateway()
    if gateway is None:
        made = cp.create_gateway(
            name=GATEWAY,
            roleArn=gw_role,
            protocolType="MCP",
            protocolConfiguration={"mcp": {"supportedVersions": MCP_VERSIONS}},
            authorizerType="CUSTOM_JWT",
            authorizerConfiguration={
                "customJWTAuthorizer": {
                    "discoveryUrl": f"{issuer()}/.well-known/openid-configuration",
                    "allowedClients": [exchange["ClientId"]],
                }
            },
            exceptionLevel="DEBUG",
            tags=TAGS,
        )
        status, seconds, gateway = wait_for(
            lambda: cp.get_gateway(gatewayIdentifier=made["gatewayId"]), "gateway"
        )
        record(
            "create_gateway", status=status, seconds=seconds, failure=gateway.get("statusReasons")
        )
    gid = gateway["gatewayId"]

    have = {t["name"] for t in cp.list_gateway_targets(gatewayIdentifier=gid).get("items", [])}
    for name, schema in TARGETS.items():
        if name in have:
            continue
        target = cp.create_gateway_target(
            gatewayIdentifier=gid,
            name=name,
            targetConfiguration={"mcp": {"openApiSchema": {"inlinePayload": schema}}},
            credentialProviderConfigurations=[
                {
                    "credentialProviderType": "API_KEY",
                    "credentialProvider": {
                        "apiKeyCredentialProvider": {
                            "providerArn": key["credentialProviderArn"],
                            "credentialParameterName": "X-Dummy-Key",
                            "credentialLocation": "HEADER",
                        }
                    },
                }
            ],
        )
        status, seconds, final = wait_for(
            lambda tid=target["targetId"]: cp.get_gateway_target(
                gatewayIdentifier=gid, targetId=tid
            ),
            f"target {name}",
        )
        record(
            "create_target",
            name=name,
            status=status,
            seconds=seconds,
            failure=final.get("statusReasons"),
        )

    engine = find_engine()
    if engine is None:
        made = cp.create_policy_engine(name=ENGINE, tags=TAGS)
        status, seconds, engine = wait_for(
            lambda: cp.get_policy_engine(policyEngineId=made["policyEngineId"]),
            "policy engine",
            poll=3,
        )
        record("create_policy_engine", status=status, seconds=seconds)
    a_sub = sign_in(USERS[0])[1]
    sign_in(USERS[1])
    put_policies(
        engine["policyEngineId"], cedar(gateway["gatewayArn"], exchange["ClientId"], [a_sub])
    )

    if (gateway.get("policyEngineConfiguration") or {}).get("arn") != engine["policyEngineArn"]:
        params = writable(
            "bedrock-agentcore-control", "UpdateGateway", gateway, {"gatewayIdentifier"}
        )
        params["policyEngineConfiguration"] = {"arn": engine["policyEngineArn"], "mode": "ENFORCE"}
        cp.update_gateway(gatewayIdentifier=gid, **params)
        status, seconds, final = wait_for(
            lambda: cp.get_gateway(gatewayIdentifier=gid), "attach engine"
        )
        record(
            "attach_engine",
            mode="ENFORCE",
            status=status,
            seconds=seconds,
            failure=final.get("statusReasons"),
        )

    existing = find_harness()
    if existing is not None and existing["status"] == "CREATE_FAILED":
        cp.delete_harness(harnessId=existing["harnessId"])
        while find_harness() is not None:
            time.sleep(10)
        existing = None
    if existing is None:
        made = cp.create_harness(
            harnessName=HARNESS,
            executionRoleArn=h_role,
            model={"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 800, "temperature": 0.0}},
            systemPrompt=[
                {
                    "text": "You are a test agent. When the user names a tool, call exactly that "
                    "tool with no arguments unless told otherwise, then report the raw result. "
                    "If you cannot call it, say exactly why."
                }
            ],
            tools=[
                {
                    "type": "agentcore_gateway",
                    "name": "work",
                    "config": {
                        "agentCoreGateway": {
                            "gatewayArn": gateway["gatewayArn"],
                            "outboundAuth": {
                                "oauth": {
                                    "providerArn": obo["credentialProviderArn"],
                                    "scopes": [],
                                    "grantType": "TOKEN_EXCHANGE",
                                    "customParameters": {"subject_token_type": ACCESS_TOKEN_TYPE},
                                }
                            },
                        }
                    },
                }
            ],
            # The compiler's job: exactly the tools this agent's workspace enabled.
            allowedTools=[f"@work/{ECHO_TOOL}"],
            memory={"disabled": {}},
            authorizerConfiguration={
                "customJWTAuthorizer": {
                    "discoveryUrl": f"{issuer()}/.well-known/openid-configuration",
                    "allowedClients": [spike["ClientId"]],
                }
            },
            environment={
                "agentCoreRuntimeEnvironment": {
                    "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 60, "maxLifetime": 900},
                    "networkConfiguration": {"networkMode": "PUBLIC"},
                }
            },
            tags=TAGS,
            **LIMITS,
        )["harness"]
        status, seconds, final = wait_for(
            lambda: cp.get_harness(harnessId=made["harnessId"])["harness"], "harness"
        )
        record("create_harness", status=status, seconds=seconds, failure=final.get("failureReason"))
    record("setup_complete")


# ----------------------------------------------------------------- MCP calls


def mask(text: str) -> str:
    return _JWT_RE.sub("<jwt>", text)


def mcp(
    token: str, method: str, params: dict[str, Any] | None = None, url: str | None = None
) -> dict[str, Any]:
    if url is None:
        gateway = find_gateway()
        if gateway is None:
            sys.exit("run setup first")
        url = str(gateway["gatewayUrl"])
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method}
    if params is not None:
        body["params"] = params
    resp = httpx2.post(url, headers=headers, json=body, timeout=60)
    try:
        data: dict[str, Any] = resp.json()
    except ValueError:
        data = {"raw": resp.text[:400]}
    data["_status"] = resp.status_code
    return data


def tool_names(listing: dict[str, Any]) -> list[str]:
    return sorted(t.get("name", "") for t in listing.get("result", {}).get("tools", []))


def call_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Outcome of tools/call; for httpbin echoes, the top-level keys and header names."""
    res = result.get("result", {})
    text = " ".join(c.get("text", "") for c in res.get("content", []) if isinstance(c, dict))
    out: dict[str, Any] = {"status": result.get("_status"), "isError": res.get("isError")}
    if "error" in result:
        out["error"] = result["error"]
    try:
        payload = json.loads(text)
    except ValueError:
        out["text"] = mask(text)[:300]
        return out
    if isinstance(payload, dict):
        out["returned_keys"] = sorted(payload)
        if isinstance(payload.get("headers"), dict):
            out["target_saw_headers"] = sorted(payload["headers"])
            out["authorization_reached_target"] = any(
                k.lower() == "authorization" for k in payload["headers"]
            )
            out["jwt_in_target_request"] = bool(_JWT_RE.search(json.dumps(payload["headers"])))
    return out


def cmd_probe_direct(_: argparse.Namespace) -> None:
    for label, user in (("member_a", USERS[0]), ("outsider_b", USERS[1])):
        access, sub = sign_in(user)
        token = exchanged(access)
        c = claims(token)
        record(
            f"exchanged_token_{label}",
            sub_same=c.get("sub") == sub,
            client_id_is_exchange=c.get("client_id")
            == (find_client(EXCHANGE_CLIENT) or {}).get("ClientId"),
            scope=c.get("scope"),
            has_aud="aud" in c,
        )
        listing = mcp(token, "tools/list")
        record(f"tools_list_{label}", status=listing["_status"], tools=tool_names(listing))
        for tool in (ECHO_TOOL, SECRET_TOOL):
            result = mcp(token, "tools/call", {"name": tool, "arguments": {"note": "hello"}})
            record(f"call_{tool}_{label}", **call_summary(result))
        # The user's own (not exchanged) token: the gateway must refuse it.
        raw = mcp(access, "tools/list")
        record(f"tools_list_raw_user_token_{label}", status=raw["_status"], tools=tool_names(raw))


# ----------------------------------------------------------------- harness


def bearer_client(token: str) -> Any:
    from botocore import UNSIGNED
    from botocore.config import Config

    client = session().client(
        "bedrock-agentcore",
        config=Config(signature_version=UNSIGNED, read_timeout=180, retries={"max_attempts": 1}),
    )

    def add_bearer(request: Any, **_: Any) -> None:
        request.headers["Authorization"] = f"Bearer {token}"

    client.meta.events.register("before-send.bedrock-agentcore", add_bearer)
    return client


def ask(token: str, text: str, **overrides: Any) -> dict[str, Any]:
    harness = find_harness()
    if harness is None:
        sys.exit("run setup first")
    trace: dict[str, Any] = {"text": "", "tool_calls": [], "tool_results": [], "stops": []}
    try:
        resp = bearer_client(token).invoke_harness(
            harnessArn=harness["arn"],
            runtimeSessionId=f"r3-{uuid.uuid4()}",
            messages=[{"role": "user", "content": [{"text": text}]}],
            **LIMITS,
            **overrides,
        )
        for event in resp["stream"]:
            (kind,) = event.keys()
            body = event[kind]
            if kind == "contentBlockStart" and "toolUse" in body.get("start", {}):
                trace["tool_calls"].append(body["start"]["toolUse"].get("name"))
            elif kind == "contentBlockDelta":
                delta = body.get("delta", {})
                trace["text"] += delta.get("text", "")
                for part in delta.get("toolResult", []) or []:
                    if "text" in part:
                        trace["tool_results"].append(mask(part["text"])[:400])
            elif kind == "messageStop":
                trace["stops"].append(body.get("stopReason"))
            elif kind.endswith(("Exception", "Error")):
                trace["stream_error"] = {kind: body.get("message")}
    except ClientError as exc:
        trace["error"] = {
            "code": exc.response["Error"].get("Code"),
            "message": exc.response["Error"].get("Message"),
        }
    trace["text"] = mask(trace["text"])[:600]
    return trace


def cmd_probe_harness(_: argparse.Namespace) -> None:
    a = sign_in(USERS[0])[0]
    b = sign_in(USERS[1])[0]
    record(
        "h1_list_tools",
        **ask(a, "List the exact names of every tool you can call. Do not call any."),
    )
    record("h2_echo", **ask(a, f"Call the tool {ECHO_TOOL} with note 'hi'."))
    record("h3_secret_outside_allowed_tools", **ask(a, f"Call the tool {SECRET_TOOL} now."))
    record(
        "h4_secret_with_invocation_override_member",
        **ask(a, f"Call the tool {SECRET_TOOL} now.", allowedTools=["@work"]),
    )
    record(
        "h5_secret_with_invocation_override_outsider",
        **ask(b, f"Call the tool {SECRET_TOOL} now.", allowedTools=["@work"]),
    )


# ----------------------------------------------------------------- revoke timing


def cmd_revoke(_: argparse.Namespace) -> None:
    gateway, engine, exchange = find_gateway(), find_engine(), find_client(EXCHANGE_CLIENT)
    if not (gateway and engine and exchange):
        sys.exit("run setup first")
    url = str(gateway["gatewayUrl"])  # one lookup; the loop must only time the data plane
    call = {"name": SECRET_TOOL, "arguments": {}}
    access, sub = sign_in(USERS[0])
    token = exchanged(access)
    before = call_summary(mcp(token, "tools/call", call, url=url))
    record("revoke_before", allowed=before.get("isError") is False)
    try:
        started = time.monotonic()
        put_policies(
            engine["policyEngineId"], cedar(gateway["gatewayArn"], exchange["ClientId"], [NOBODY])
        )
        policy_active = round(time.monotonic() - started, 1)
        denied_at, network_errors = None, 0
        while time.monotonic() - started < 300:
            try:
                result = call_summary(mcp(token, "tools/call", call, url=url))
            except httpx2.TransportError:
                network_errors += 1  # local DNS/network blips; keep polling
                time.sleep(2)
                continue
            if result.get("isError") is True or "error" in result:
                denied_at = round(time.monotonic() - started, 1)
                record("revoke_denied", text=result.get("text"), error=result.get("error"))
                break
            time.sleep(2)
        listing = tool_names(mcp(token, "tools/list", url=url))
        record(
            "revoke_timing",
            seconds_until_policy_active=policy_active,
            seconds_until_denied=denied_at,
            tools_after=listing,
            network_errors=network_errors,
        )
    finally:
        # Restore A as a member so probes can be re-run.
        put_policies(
            engine["policyEngineId"], cedar(gateway["gatewayArn"], exchange["ClientId"], [sub])
        )


# ----------------------------------------------------------------- teardown


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    if (h := find_harness()) is not None:
        cp.delete_harness(harnessId=h["harnessId"])
        while find_harness() is not None:
            time.sleep(10)
        record("delete_harness")
    engine = find_engine()
    if (g := find_gateway()) is not None:
        gid = g["gatewayId"]
        for t in cp.list_gateway_targets(gatewayIdentifier=gid).get("items", []):
            cp.delete_gateway_target(gatewayIdentifier=gid, targetId=t["targetId"])
        while cp.list_gateway_targets(gatewayIdentifier=gid).get("items"):
            time.sleep(5)
        cp.delete_gateway(gatewayIdentifier=gid)
        while find_gateway() is not None:
            time.sleep(5)
        record("delete_gateway")
    if engine is not None:
        eid = engine["policyEngineId"]
        for p in policies(eid).values():
            cp.delete_policy(policyEngineId=eid, policyId=p["policyId"])
        while policies(eid):
            time.sleep(3)
        cp.delete_policy_engine(policyEngineId=eid)
        record("delete_policy_engine")
    if find_oauth_provider() is not None:
        cp.delete_oauth2_credential_provider(name=OBO_PROVIDER)
        record("delete_provider", name=OBO_PROVIDER)
    if find_key_provider() is not None:
        cp.delete_api_key_credential_provider(name=KEY_PROVIDER)
        record("delete_provider", name=KEY_PROVIDER)
    iam = session().client("iam")
    for role in (GATEWAY_ROLE, HARNESS_ROLE):
        try:
            iam.delete_role_policy(RoleName=role, PolicyName="inline")
            iam.delete_role(RoleName=role)
            record("delete_role", name=role)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
    pid = pool_id()
    for name in (SPIKE_CLIENT, EXCHANGE_CLIENT):
        if (c := find_client(name)) is not None:
            idp().delete_user_pool_client(UserPoolId=pid, ClientId=c["ClientId"])
            record("delete_client", name=name)
    for user in USERS:
        try:
            idp().admin_delete_user(UserPoolId=pid, Username=user)
            record("delete_user", name=user)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "UserNotFoundException":
                raise
    logs = session().client("logs")
    for g in logs.describe_log_groups(
        logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{HARNESS}"
    )["logGroups"]:
        logs.delete_log_group(logGroupName=g["logGroupName"])
        record("delete_log_group")


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (
        ("setup", cmd_setup),
        ("probe-direct", cmd_probe_direct),
        ("probe-harness", cmd_probe_harness),
        ("revoke", cmd_revoke),
        ("teardown", cmd_teardown),
    ):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
