"""R2a spike: Cognito + JWT-inbound harness + session pinning + bypass attempts.

Creates real AWS resources. Run deliberately:

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2_identity.py setup      # pools, clients, role, JWT harness
    uv run python spikes/r2_identity.py test       # experiments (add --with-expiry: +6 min)
    uv run python spikes/r2_identity.py iam        # policy-simulator checks, no resources
    uv run python spikes/r2_identity.py status
    uv run python spikes/r2_identity.py teardown

Test users get fresh random passwords on every `test` run. Passwords and tokens exist
only in memory: they are never printed, logged or written to disk.
"""

import argparse
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any

from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for

RESULTS = REPO / "docs" / "research" / "r2"
record = Recorder(RESULTS)

POOL = "cordin-r2"
OTHER_POOL = "cordin-r2-other-issuer"
BFF_CLIENT = "cordin-bff"
OTHER_CLIENT = "cordin-other-client"
HARNESS = "cordin_r2_jwt"
ROLE = "cordin-r2-harness-exec"
TAGS = {"project": "cordin-ai", "purpose": "r2-spike"}
MODEL = "us.amazon.nova-2-lite-v1:0"
LIMITS = {"maxIterations": 4, "maxTokens": 2000, "timeoutSeconds": 120}
USERS = ("r2-user-a@example.com", "r2-user-b@example.com")
OTHER_USER = "r2-other-issuer@example.com"
LOCAL_CALLBACK = "http://localhost:8000/auth/callback"
IAM_PROPAGATION_SECONDS = 60


def idp() -> Any:
    return session().client("cognito-idp")


def control() -> Any:
    return session().client("bedrock-agentcore-control")


# ----------------------------------------------------------------- cognito lookup


def find_pool(name: str) -> str | None:
    for page in idp().get_paginator("list_user_pools").paginate(MaxResults=60):
        for pool in page["UserPools"]:
            if pool["Name"] == name:
                return str(pool["Id"])
    return None


def find_client(pool_id: str, name: str) -> dict[str, Any] | None:
    for page in (
        idp().get_paginator("list_user_pool_clients").paginate(UserPoolId=pool_id, MaxResults=60)
    ):
        for c in page["UserPoolClients"]:
            if c["ClientName"] == name:
                resp = idp().describe_user_pool_client(UserPoolId=pool_id, ClientId=c["ClientId"])
                return dict(resp["UserPoolClient"])
    return None


def issuer(pool_id: str) -> str:
    return f"https://cognito-idp.{REGION}.amazonaws.com/{pool_id}"


def ensure_pool(name: str) -> str:
    if (pool_id := find_pool(name)) is not None:
        return pool_id
    resp = idp().create_user_pool(
        PoolName=name,
        UserPoolTier="ESSENTIALS",
        UsernameAttributes=["email"],
        AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},  # no self sign-up
        Policies={
            "PasswordPolicy": {
                "MinimumLength": 14,
                "RequireUppercase": True,
                "RequireLowercase": True,
                "RequireNumbers": True,
                "RequireSymbols": True,
            }
        },
        DeletionProtection="INACTIVE",  # spike pool; teardown deletes it
        UserPoolTags=TAGS,
    )
    pool_id = str(resp["UserPool"]["Id"])
    record("create_pool", name=name, pool_id=pool_id)
    return pool_id


def ensure_domain(pool_id: str) -> str:
    current = idp().describe_user_pool(UserPoolId=pool_id)["UserPool"].get("Domain")
    if current:
        return str(current)
    prefix = f"cordin-r2-{secrets.token_hex(4)}"  # prefix domains are globally unique
    idp().create_user_pool_domain(Domain=prefix, UserPoolId=pool_id, ManagedLoginVersion=1)
    record("create_domain", domain=f"{prefix}.auth.{REGION}.amazoncognito.com")
    return prefix


def ensure_client(pool_id: str, name: str, *, confidential: bool) -> dict[str, Any]:
    if (existing := find_client(pool_id, name)) is not None:
        return existing
    params: dict[str, Any] = {
        "UserPoolId": pool_id,
        "ClientName": name,
        "GenerateSecret": confidential,
        # Admin password auth is enabled only in this spike pool so tests can sign
        # in without a browser. It requires IAM credentials, so end users cannot use it.
        "ExplicitAuthFlows": ["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        "AccessTokenValidity": 5,  # Cognito's minimum; used by the expiry test
        "IdTokenValidity": 5,
        "RefreshTokenValidity": 1,
        "TokenValidityUnits": {
            "AccessToken": "minutes",
            "IdToken": "minutes",
            "RefreshToken": "days",
        },
        "PreventUserExistenceErrors": "ENABLED",
        "EnableTokenRevocation": True,
    }
    if confidential:
        params |= {
            "AllowedOAuthFlows": ["code"],
            "AllowedOAuthFlowsUserPoolClient": True,
            "AllowedOAuthScopes": ["openid", "email", "profile"],
            "CallbackURLs": [LOCAL_CALLBACK],
            "SupportedIdentityProviders": ["COGNITO"],
        }
    client = idp().create_user_pool_client(**params)["UserPoolClient"]
    record("create_client", name=name, confidential=confidential, client_id=client["ClientId"])
    return dict(client)


# ----------------------------------------------------------------- role + harness


def role_documents() -> tuple[dict[str, Any], dict[str, Any]]:
    acct = account_id()
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": acct},
                    "ArnLike": {
                        "aws:SourceArn": [
                            f"arn:aws:bedrock-agentcore:{REGION}:{acct}:harness/*",
                            f"arn:aws:bedrock-agentcore:{REGION}:{acct}:runtime/*",
                        ]
                    },
                },
            }
        ],
    }
    logs = f"arn:aws:logs:{REGION}:{acct}:log-group:/aws/bedrock-agentcore/runtimes/*"
    permissions = {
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
                "Sid": "EcrPublicPull",
                "Effect": "Allow",
                "Action": ["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"],
                "Resource": "*",
            },
            {
                "Sid": "XRay",
                "Effect": "Allow",
                "Action": [
                    "xray:PutTraceSegments",
                    "xray:PutTelemetryRecords",
                    "xray:GetSamplingRules",
                    "xray:GetSamplingTargets",
                ],
                "Resource": "*",
            },
            {
                "Sid": "LogsGroup",
                "Effect": "Allow",
                "Action": ["logs:CreateLogGroup", "logs:DescribeLogStreams"],
                "Resource": logs,
            },
            {
                "Sid": "LogsDescribe",
                "Effect": "Allow",
                "Action": "logs:DescribeLogGroups",
                "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:*",
            },
            {
                "Sid": "LogsStream",
                "Effect": "Allow",
                "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                "Resource": f"{logs}:log-stream:*",
            },
            {
                "Sid": "LogsResourcePolicyForSpans",
                "Effect": "Allow",
                "Action": "logs:PutResourcePolicy",
                "Resource": "*",
            },
            {
                "Sid": "Metrics",
                "Effect": "Allow",
                "Action": "cloudwatch:PutMetricData",
                "Resource": "*",
                "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}},
            },
            {
                "Sid": "WorkloadIdentity",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [
                    f"arn:aws:bedrock-agentcore:{REGION}:{acct}:workload-identity-directory/default",
                    f"arn:aws:bedrock-agentcore:{REGION}:{acct}:workload-identity-directory/default/workload-identity/harness_{HARNESS}-*",
                ],
            },
        ],
    }
    return trust, permissions


def ensure_role() -> tuple[str, bool]:
    """Returns (arn, changed). Writes IAM only when something differs."""
    iam = session().client("iam")
    trust, permissions = role_documents()
    try:
        role = iam.get_role(RoleName=ROLE)["Role"]
        changed = role["AssumeRolePolicyDocument"] != trust
        if changed:
            iam.update_assume_role_policy(RoleName=ROLE, PolicyDocument=json.dumps(trust))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role = iam.create_role(
            RoleName=ROLE,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="R2 spike: execution role for the cordin_r2_jwt harness",
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]
        changed = True
    try:
        current = iam.get_role_policy(RoleName=ROLE, PolicyName="harness-execution")
        policy_changed = current["PolicyDocument"] != permissions
    except ClientError:
        policy_changed = True
    if policy_changed:
        iam.put_role_policy(
            RoleName=ROLE, PolicyName="harness-execution", PolicyDocument=json.dumps(permissions)
        )
    return str(role["Arn"]), changed or policy_changed


def find_harness() -> dict[str, Any] | None:
    cp = control()
    token = None
    while True:
        page = cp.list_harnesses(**({"nextToken": token} if token else {}))
        for h in page.get("harnesses", []):
            if h["harnessName"] == HARNESS:
                return dict(cp.get_harness(harnessId=h["harnessId"])["harness"])
        token = page.get("nextToken")
        if not token:
            return None


def ensure_harness(role_arn: str, pool_id: str, bff_client_id: str) -> dict[str, Any]:
    existing = find_harness()
    if existing is not None and existing["status"] != "CREATE_FAILED":
        return existing
    cp = control()
    if existing is not None:
        cp.delete_harness(harnessId=existing["harnessId"])
        while find_harness() is not None:
            time.sleep(10)
    resp = cp.create_harness(
        harnessName=HARNESS,
        executionRoleArn=role_arn,
        model={"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 500, "temperature": 0.0}},
        systemPrompt=[{"text": "You are a concise assistant used for identity testing."}],
        # An inline tool keeps the tool surface explicit; with allowedTools omitted the
        # harness would enable its recommended built-ins, including shell.
        tools=[
            {
                "type": "inline_function",
                "name": "noop",
                "config": {
                    "inlineFunction": {
                        "description": "Does nothing. Never needed.",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                },
            }
        ],
        allowedTools=["@noop"],
        memory={"disabled": {}},
        authorizerConfiguration={
            "customJWTAuthorizer": {
                "discoveryUrl": f"{issuer(pool_id)}/.well-known/openid-configuration",
                "allowedClients": [bff_client_id],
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
        lambda: cp.get_harness(harnessId=resp["harnessId"])["harness"], "create_harness"
    )
    record(
        "create_harness",
        status=status,
        seconds=seconds,
        harness_id=resp["harnessId"],
        failure=final.get("failureReason"),
    )
    return dict(final)


def cmd_setup(_: argparse.Namespace) -> None:
    pool_id = ensure_pool(POOL)
    domain = ensure_domain(pool_id)
    bff = ensure_client(pool_id, BFF_CLIENT, confidential=True)
    other = ensure_client(pool_id, OTHER_CLIENT, confidential=False)
    other_pool = ensure_pool(OTHER_POOL)
    other_pool_client = ensure_client(other_pool, OTHER_CLIENT, confidential=False)
    record(
        "cognito_ready",
        pool_id=pool_id,
        domain=domain,
        bff_client=bff["ClientId"],
        other_client=other["ClientId"],
        other_pool=other_pool,
        other_pool_client=other_pool_client["ClientId"],
    )
    role_arn, changed = ensure_role()
    if changed:
        # A harness created while IAM is still propagating fails role validation (R1).
        record("role_written", wait_seconds=IAM_PROPAGATION_SECONDS)
        time.sleep(IAM_PROPAGATION_SECONDS)
    harness = ensure_harness(role_arn, pool_id, bff["ClientId"])
    record("setup_complete", harness_status=harness["status"], harness_id=harness["harnessId"])


# ----------------------------------------------------------------- tokens


def secret_hash(username: str, client: dict[str, Any]) -> str:
    digest = hmac.new(
        client["ClientSecret"].encode(), (username + client["ClientId"]).encode(), hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode()


def ensure_user(pool_id: str, username: str) -> str:
    """Create or reset a test user with a fresh random password; returns the password."""
    password = secrets.token_urlsafe(24) + "aA1!"
    try:
        idp().admin_create_user(
            UserPoolId=pool_id,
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
        UserPoolId=pool_id, Username=username, Password=password, Permanent=True
    )
    return password


def sign_in(pool_id: str, client: dict[str, Any], username: str, password: str) -> dict[str, str]:
    params = {"USERNAME": username, "PASSWORD": password}
    if client.get("ClientSecret"):
        params["SECRET_HASH"] = secret_hash(username, client)
    result = idp().admin_initiate_auth(
        UserPoolId=pool_id,
        ClientId=client["ClientId"],
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters=params,
    )["AuthenticationResult"]
    return {"access": result["AccessToken"], "id": result["IdToken"]}


def claims(token: str) -> dict[str, Any]:
    """Decode (not verify) a JWT payload, to record which claims Cognito sets."""
    payload = token.split(".")[1]
    data: dict[str, Any] = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return data


def tamper(token: str) -> str:
    head, body, sig = token.split(".")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    return f"{head}.{body}.{flipped}"


# ----------------------------------------------------------------- data plane


def bearer_client(token: str) -> Any:
    """bedrock-agentcore client that sends `Authorization: Bearer` and no SigV4."""
    client = session().client(
        "bedrock-agentcore",
        config=Config(signature_version=UNSIGNED, read_timeout=120, retries={"max_attempts": 1}),
    )

    def add_bearer(request: Any, **_: Any) -> None:
        request.headers["Authorization"] = f"Bearer {token}"

    # Prefix registration: fires for every operation on this client.
    client.meta.events.register("before-send.bedrock-agentcore", add_bearer)
    return client


@dataclass
class Outcome:
    ok: bool
    detail: dict[str, Any]


def attempt(fn: Any) -> Outcome:
    """Run a call and drain its event stream; classify success or rejection."""
    try:
        resp = fn()
        kinds: list[str] = []
        text: list[str] = []
        for event in resp.get("stream", []):
            (kind,) = event.keys()
            kinds.append(kind)
            if kind == "contentBlockDelta":
                text.append(event[kind].get("delta", {}).get("text", ""))
            elif kind == "chunk":
                # Command API stream: contentStart / contentDelta(stdout,stderr) / contentStop.
                chunk = event[kind]
                if "contentDelta" in chunk:
                    delta = chunk["contentDelta"]
                    text.append(str(delta.get("stdout", "")) + str(delta.get("stderr", "")))
                elif "contentStop" in chunk:
                    stop = chunk["contentStop"]
                    kinds.append(f"exit={stop.get('exitCode')} status={stop.get('status')}")
            if kind.endswith("Exception") or kind.endswith("Error"):
                return Outcome(False, {"stream_error": kind, "message": event[kind].get("message")})
        return Outcome(True, {"events": sorted(set(kinds)), "text": "".join(text)[:200]})
    except ClientError as exc:
        err = exc.response.get("Error", {})
        return Outcome(
            False,
            {
                "code": err.get("Code"),
                "http": exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
                "message": err.get("Message"),
            },
        )


def invoke(client: Any, harness_arn: str, sid: str, text: str) -> Outcome:
    return attempt(
        lambda: client.invoke_harness(
            harnessArn=harness_arn,
            runtimeSessionId=sid,
            messages=[{"role": "user", "content": [{"text": text}]}],
            **LIMITS,
        )
    )


def run_command(client: Any, harness_arn: str, sid: str) -> Outcome:
    return attempt(
        lambda: client.invoke_agent_runtime_command(
            agentRuntimeArn=harness_arn,
            runtimeSessionId=sid,
            body={"command": "echo cordin-probe", "timeout": 10},
        )
    )


def expect(name: str, outcome: Outcome, *, want_ok: bool) -> None:
    record(
        "experiment",
        name=name,
        expected="allowed" if want_ok else "rejected",
        result="allowed" if outcome.ok else "rejected",
        matches=outcome.ok == want_ok,
        **outcome.detail,
    )


def cmd_test(args: argparse.Namespace) -> None:
    pool_id = find_pool(POOL)
    other_pool = find_pool(OTHER_POOL)
    harness = find_harness()
    if not (pool_id and other_pool and harness and harness["status"] == "READY"):
        sys.exit("run setup first (harness must be READY)")
    bff = find_client(pool_id, BFF_CLIENT)
    other = find_client(pool_id, OTHER_CLIENT)
    other_pool_client = find_client(other_pool, OTHER_CLIENT)
    if not (bff and other and other_pool_client):
        sys.exit("app clients missing: run setup first")
    arn = harness["arn"]

    pw = {u: ensure_user(pool_id, u) for u in USERS}
    other_pw = ensure_user(other_pool, OTHER_USER)
    a = sign_in(pool_id, bff, USERS[0], pw[USERS[0]])
    b = sign_in(pool_id, bff, USERS[1], pw[USERS[1]])
    a_other_client = sign_in(pool_id, other, USERS[0], pw[USERS[0]])
    foreign = sign_in(other_pool, other_pool_client, OTHER_USER, other_pw)

    shape = claims(a["access"])
    record(
        "access_token_claims",
        keys=sorted(shape),
        token_use=shape.get("token_use"),
        has_client_id="client_id" in shape,
        has_aud="aud" in shape,
        scope=shape.get("scope"),
    )

    sid = f"r2-{uuid.uuid4()}"
    expect(
        "A invokes with bff-client access token",
        invoke(bearer_client(a["access"]), arn, sid, "Reply with the word OK."),
        want_ok=True,
    )
    expect(
        "A continues the same session",
        invoke(bearer_client(a["access"]), arn, sid, "Reply with the word AGAIN."),
        want_ok=True,
    )
    expect(
        "B uses A's session id (session pinning)",
        invoke(bearer_client(b["access"]), arn, sid, "Reply with the word OK."),
        want_ok=False,
    )
    expect(
        "B invokes own new session",
        invoke(bearer_client(b["access"]), arn, f"r2-{uuid.uuid4()}", "Reply OK."),
        want_ok=True,
    )
    expect(
        "A's token from another app client (allowedClients)",
        invoke(bearer_client(a_other_client["access"]), arn, f"r2-{uuid.uuid4()}", "OK?"),
        want_ok=False,
    )
    expect(
        "token from another user pool (issuer)",
        invoke(bearer_client(foreign["access"]), arn, f"r2-{uuid.uuid4()}", "OK?"),
        want_ok=False,
    )
    expect(
        "ID token instead of access token",
        invoke(bearer_client(a["id"]), arn, f"r2-{uuid.uuid4()}", "OK?"),
        want_ok=False,
    )
    expect(
        "tampered signature",
        invoke(bearer_client(tamper(a["access"])), arn, f"r2-{uuid.uuid4()}", "OK?"),
        want_ok=False,
    )
    expect(
        "SigV4 admin caller on a JWT harness",
        invoke(session().client("bedrock-agentcore"), arn, f"r2-{uuid.uuid4()}", "OK?"),
        want_ok=False,
    )
    # The command API is not governed by allowedTools. If a valid user token can run shell
    # commands, the backend must never expose it, and the harness needs other controls.
    expect(
        "A's token runs a shell command in A's session (InvokeAgentRuntimeCommand)",
        run_command(bearer_client(a["access"]), arn, sid),
        want_ok=False,
    )
    expect(
        "B's token runs a shell command in A's session",
        run_command(bearer_client(b["access"]), arn, sid),
        want_ok=False,
    )

    # Blast radius of the command path: what can a command in the session reach?
    # Prints only counts and HTTP status codes, never values, so no secret is captured.
    probe = (
        "echo env_aws_vars=$(env | grep -c '^AWS_'); "
        "echo env_total=$(env | wc -l); "
        "echo mmds_root=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "
        "http://169.254.169.254/ 2>/dev/null || echo unreachable); "
        "echo mmds_iam=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/ 2>/dev/null "
        "|| echo unreachable); "
        "echo whoami=$(whoami)"
    )
    outcome = attempt(
        lambda: bearer_client(a["access"]).invoke_agent_runtime_command(
            agentRuntimeArn=arn,
            runtimeSessionId=sid,
            body={"command": probe, "timeout": 15},
        )
    )
    record("command_blast_radius_probe", ok=outcome.ok, **outcome.detail)

    if args.with_expiry:
        record("expiry_wait", seconds=330)
        time.sleep(330)
        expect(
            "expired access token",
            invoke(bearer_client(a["access"]), arn, f"r2-{uuid.uuid4()}", "OK?"),
            want_ok=False,
        )


# ----------------------------------------------------------------- IAM (simulator)


def cmd_iam(_: argparse.Namespace) -> None:
    """Prove the planned backend policy denies command/shell and admin APIs, using the
    IAM policy simulator (no role is created, nothing is invoked)."""
    harness = find_harness()
    arn = (
        harness["arn"]
        if harness
        else f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:harness/x"
    )
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvokeOnly",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:InvokeHarness",
                    "bedrock-agentcore:InvokeAgentRuntime",
                ],
                "Resource": [arn, f"{arn}/harness-endpoint/*"],
            },
            {
                "Sid": "NeverCommandsOrAdmin",
                "Effect": "Deny",
                "Action": [
                    "bedrock-agentcore:InvokeAgentRuntimeCommand",
                    "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
                    "bedrock-agentcore:InvokeAgentRuntimeForUser",
                    "bedrock-agentcore:CreateHarness",
                    "bedrock-agentcore:UpdateHarness",
                    "bedrock-agentcore:DeleteHarness",
                    "bedrock-agentcore:UpdateHarnessEndpoint",
                ],
                "Resource": "*",
            },
        ],
    }
    actions = [
        "bedrock-agentcore:InvokeHarness",
        "bedrock-agentcore:InvokeAgentRuntime",
        "bedrock-agentcore:InvokeAgentRuntimeCommand",
        "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
        "bedrock-agentcore:InvokeAgentRuntimeForUser",
        "bedrock-agentcore:UpdateHarness",
        "bedrock-agentcore:UpdateHarnessEndpoint",
    ]
    resp = (
        session()
        .client("iam")
        .simulate_custom_policy(
            PolicyInputList=[json.dumps(policy)], ActionNames=actions, ResourceArns=[arn]
        )
    )
    for r in resp["EvaluationResults"]:
        record("iam_simulation", action=r["EvalActionName"], decision=r["EvalDecision"])


# ----------------------------------------------------------------- status / teardown


def cmd_status(_: argparse.Namespace) -> None:
    h = find_harness()
    print(
        json.dumps(
            {
                "pool": find_pool(POOL),
                "other_pool": find_pool(OTHER_POOL),
                "harness": {k: h.get(k) for k in ("harnessId", "status")} if h else None,
            },
            indent=2,
        )
    )


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    if (h := find_harness()) is not None:
        cp.delete_harness(harnessId=h["harnessId"])
        while find_harness() is not None:
            time.sleep(10)
        record("delete_harness", harness_id=h["harnessId"])
    for name in (POOL, OTHER_POOL):
        if (pool_id := find_pool(name)) is None:
            continue
        domain = idp().describe_user_pool(UserPoolId=pool_id)["UserPool"].get("Domain")
        if domain:
            idp().delete_user_pool_domain(Domain=domain, UserPoolId=pool_id)
        idp().delete_user_pool(UserPoolId=pool_id)
        record("delete_pool", name=name)
    iam = session().client("iam")
    try:
        iam.delete_role_policy(RoleName=ROLE, PolicyName="harness-execution")
        iam.delete_role(RoleName=ROLE)
        record("delete_role", name=ROLE)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise


def cmd_probe_credentials(_: argparse.Namespace) -> None:
    """Can a command run with a user's token reach the execution role's credentials?

    Prints HTTP status codes, AWS_ variable NAMES and line counts only. The credential
    document itself is never requested, so no secret enters the output.
    """
    pool_id = find_pool(POOL)
    harness = find_harness()
    if not (pool_id and harness):
        sys.exit("run setup first")
    bff = find_client(pool_id, BFF_CLIENT)
    if bff is None:
        sys.exit("bff client missing")
    password = ensure_user(pool_id, USERS[0])
    token = sign_in(pool_id, bff, USERS[0], password)["access"]
    probe = (
        "echo aws_var_names=$(env | grep '^AWS_' | cut -d= -f1 | sort | tr '\\n' ' '); "
        "T=$(curl -s -X PUT --max-time 3 -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "
        "http://169.254.169.254/latest/api/token); "
        'echo token_issued=$([ -n "$T" ] && echo yes || echo no); '
        "echo role_list_status=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "
        '-H "X-aws-ec2-metadata-token: $T" '
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/); "
        'echo role_count=$(curl -s --max-time 3 -H "X-aws-ec2-metadata-token: $T" '
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/ | grep -c .)"
    )
    outcome = attempt(
        lambda: bearer_client(token).invoke_agent_runtime_command(
            agentRuntimeArn=harness["arn"],
            runtimeSessionId=f"r2-{uuid.uuid4()}",
            body={"command": probe, "timeout": 15},
        )
    )
    record("command_credentials_probe", ok=outcome.ok, **outcome.detail)


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    t = sub.add_parser("test")
    t.add_argument("--with-expiry", action="store_true")
    t.set_defaults(fn=cmd_test)
    sub.add_parser("iam").set_defaults(fn=cmd_iam)
    sub.add_parser("probe-credentials").set_defaults(fn=cmd_probe_credentials)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
