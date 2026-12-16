"""Task 8 live test: the app's HarnessRunner against a real harness.

Questions:
  L1  Does HarnessRunner work end to end with a user token: events, usage meter, and the
      session stopped afterwards?
  L2  Does the harness accept a client-credentials token from `cordin-invoker` (API key
      runs, Task 8 decision 1)?
  L3  After the user's refresh token is revoked (sign-out), does the harness still accept
      an access token issued from it? (Register: "Unvalidated", Task 8.)
  L4  With `allowedTools=[]`, which tools does the model see? (Task 9's compiler needs
      to know whether an empty list means none or the default set, which includes shell.)

Resources (all temporary, deleted by `teardown`): IAM role `cordin-t8-agent` (one model,
own logs), harness `cordin_t8` with a `live` endpoint (memory off), its log group (7-day
retention), Cognito client `cordin-t8-probe` and user t8-a@example.com.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t8_harness.py setup
    uv run python spikes/t8_harness.py probe
    uv run python spikes/t8_harness.py teardown

No token or secret is printed or recorded.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
from typing import Any, Final

import httpx2
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for
from cordin.domain.agents import AgentSpec
from cordin.integrations.agentcore import bearer_client_factory
from cordin.integrations.cognito import MachineTokens
from cordin.runners.base import UsageMeter
from cordin.runners.events import RunError, TextDelta
from cordin.runners.harness import HarnessRunner, HarnessTarget

RESULTS: Final = REPO / "docs" / "research" / "task-08"
record = Recorder(RESULTS)

STACK: Final = "cordin-dev-auth"
TAGS: Final = {"project": "cordin-ai", "purpose": "task-08-live-test"}
ROLE: Final = "cordin-t8-agent"
HARNESS: Final = "cordin_t8"
ENDPOINT: Final = "live"
PROBE_CLIENT: Final = "cordin-t8-probe"
USER: Final = "t8-a@example.com"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"
LIMITS: Final = {"maxIterations": 4, "maxTokens": 2000, "timeoutSeconds": 120}
LOG_PREFIX: Final = f"/aws/bedrock-agentcore/runtimes/harness_{HARNESS}"
SPEC: Final = AgentSpec.model_validate(
    {
        "name": "t8",
        "instructions": "unused: the harness version holds the instructions",
        "model": {"provider": "bedrock", "model_id": MODEL},
        "limits": {"timeout_seconds": 120},
    }
)


def idp() -> Any:
    return session().client("cognito-idp")


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def stack_output(key: str) -> str:
    stack = session().client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return str(next(o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == key))


def find_client(name: str) -> dict[str, Any] | None:
    pid = stack_output("UserPoolId")
    for page in idp().get_paginator("list_user_pool_clients").paginate(UserPoolId=pid):
        for c in page["UserPoolClients"]:
            if c["ClientName"] == name:
                return dict(
                    idp().describe_user_pool_client(UserPoolId=pid, ClientId=c["ClientId"])[
                        "UserPoolClient"
                    ]
                )
    return None


def find_harness() -> dict[str, Any] | None:
    for h in control().list_harnesses().get("harnesses", []):
        if h["harnessName"] == HARNESS:
            return dict(control().get_harness(harnessId=h["harnessId"])["harness"])
    return None


def arn(kind: str) -> str:
    return f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:{kind}"


# ----------------------------------------------------------------- setup


def role_policy() -> dict[str, Any]:
    acct = account_id()
    logs = f"arn:aws:logs:{REGION}:{acct}:log-group:{LOG_PREFIX}*"
    directory = arn("workload-identity-directory/default")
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
                "Sid": "OwnLogs",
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
                "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords"],
                "Resource": "*",
            },
            {
                "Sid": "WorkloadToken",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [directory, f"{directory}/workload-identity/harness_{HARNESS}-*"],
            },
        ],
    }


def put_role() -> str:
    iam = session().client("iam")
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id()},
                    # A harness runs on a managed runtime: both source ARNs are used (R3).
                    "ArnLike": {"aws:SourceArn": [arn("harness/*"), arn("runtime/*")]},
                },
            }
        ],
    }
    try:
        role_arn = iam.get_role(RoleName=ROLE)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=ROLE, PolicyDocument=json.dumps(trust))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role_arn = iam.create_role(
            RoleName=ROLE,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]["Arn"]
    iam.put_role_policy(
        RoleName=ROLE, PolicyName="inline", PolicyDocument=json.dumps(role_policy())
    )
    return str(role_arn)


def ensure_probe_client() -> dict[str, Any]:
    probe = find_client(PROBE_CLIENT)
    if probe is None:
        idp().create_user_pool_client(
            UserPoolId=stack_output("UserPoolId"),
            ClientName=PROBE_CLIENT,
            GenerateSecret=True,
            # Admin sign-in needs IAM credentials, so only this script can use it.
            ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
            AccessTokenValidity=60,
            TokenValidityUnits={"AccessToken": "minutes"},
            EnableTokenRevocation=True,
            PreventUserExistenceErrors="ENABLED",
        )
        record("create_client", name=PROBE_CLIENT)
        probe = find_client(PROBE_CLIENT)
    if probe is None:
        sys.exit("probe client not visible after create")
    return probe


def cmd_setup(_: argparse.Namespace) -> None:
    cp = control()
    probe = ensure_probe_client()
    role_arn = put_role()
    record("role_written", wait_seconds=60)
    time.sleep(60)  # IAM propagation
    discovery = f"{stack_output('IssuerUrl')}/.well-known/openid-configuration"
    clients = [stack_output("BffClientId"), stack_output("InvokerClientId"), probe["ClientId"]]
    harness = find_harness()
    if harness is not None and harness["status"].endswith("FAILED"):
        cp.delete_harness(harnessId=harness["harnessId"])
        while find_harness() is not None:
            time.sleep(10)
        harness = None
    if harness is None:
        made = cp.create_harness(
            harnessName=HARNESS,
            executionRoleArn=role_arn,
            model={"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 300, "temperature": 0.0}},
            systemPrompt=[
                {
                    "text": "You are a test agent. Answer in at most two sentences. When asked "
                    "which tools you can call, list their exact names, or say you have none."
                }
            ],
            allowedTools=[],  # L4: does an empty list mean no tools?
            memory={"disabled": {}},
            authorizerConfiguration={
                "customJWTAuthorizer": {"discoveryUrl": discovery, "allowedClients": clients}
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
        if status != "READY":
            sys.exit("harness failed")
        harness = find_harness()
    if harness is None:
        sys.exit("harness not visible after create")
    hid = harness["harnessId"]
    endpoints = cp.list_harness_endpoints(harnessId=hid).get("endpoints", [])
    if not any(e["endpointName"] == ENDPOINT for e in endpoints):
        cp.create_harness_endpoint(
            harnessId=hid, endpointName=ENDPOINT, targetVersion=str(harness["harnessVersion"])
        )
        status, seconds, final = wait_for(
            lambda: cp.get_harness_endpoint(harnessId=hid, endpointName=ENDPOINT)["endpoint"],
            "endpoint",
        )
        record(
            "create_endpoint", status=status, seconds=seconds, failure=final.get("failureReason")
        )
    record("setup_complete", allowed_clients=len(clients))


# ----------------------------------------------------------------- probes


def target() -> HarnessTarget:
    harness = find_harness()
    if harness is None:
        sys.exit("run setup first")
    runtime = harness["environment"]["agentCoreRuntimeEnvironment"]["agentRuntimeArn"]
    return HarnessTarget(harness_arn=harness["arn"], runtime_arn=runtime, endpoint=ENDPOINT)


def sign_in() -> tuple[str, str]:
    """(access token, refresh token) for the test user, through the probe client."""
    probe = ensure_probe_client()
    pid = stack_output("UserPoolId")
    password = secrets.token_urlsafe(18) + "aA1!"
    try:
        idp().admin_create_user(
            UserPoolId=pid,
            Username=USER,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": USER},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UsernameExistsException":
            raise
    idp().admin_set_user_password(UserPoolId=pid, Username=USER, Password=password, Permanent=True)
    digest = hmac.new(
        probe["ClientSecret"].encode(), (USER + probe["ClientId"]).encode(), hashlib.sha256
    ).digest()
    result = idp().admin_initiate_auth(
        UserPoolId=pid,
        ClientId=probe["ClientId"],
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={
            "USERNAME": USER,
            "PASSWORD": password,
            "SECRET_HASH": base64.b64encode(digest).decode(),
        },
    )["AuthenticationResult"]
    return result["AccessToken"], result["RefreshToken"]


def machine_tokens() -> MachineTokens:
    invoker = find_client("cordin-invoker")
    if invoker is None:
        sys.exit("deploy the auth stack first")
    return MachineTokens(
        domain_url=stack_output("AuthBaseUrl"),
        client_id=invoker["ClientId"],
        client_secret=invoker["ClientSecret"],
        http=httpx2.Client(follow_redirects=False),
        clock=time.time,
    )


async def run(label: str, token: str, question: str = "What is a unit test?") -> HarnessRunner:
    t = target()
    runner = HarnessRunner(t, lambda: token, bearer_client_factory(REGION))
    meter = UsageMeter()
    text, kinds, error = "", [], None
    started = time.monotonic()
    async for event in runner.run(SPEC, question, meter):
        kinds.append(event.type)
        if isinstance(event, TextDelta):
            text += event.text
        elif isinstance(event, RunError):
            error = event.code
    record(
        label,
        events=sorted(set(kinds)),
        last=kinds[-1] if kinds else None,
        error=error,
        text=text[:300],
        input_tokens=meter.input_tokens,
        output_tokens=meter.output_tokens,
        runtime_seconds=round(meter.runtime_seconds, 1),
        wall_seconds=round(time.monotonic() - started, 1),
    )
    return runner


def stopped(label: str, runner: HarnessRunner, token: str) -> None:
    """Stopping again must find no session if HarnessRunner already stopped it."""
    t = target()
    client = bearer_client_factory(REGION)(token)
    try:
        client.stop_runtime_session(
            agentRuntimeArn=t.runtime_arn, runtimeSessionId=runner.session_id, qualifier=t.endpoint
        )
        outcome = "stopped now (was still running)"
    except ClientError as exc:
        outcome = exc.response["Error"]["Code"]
    record(label, second_stop=outcome)


def set_log_retention() -> None:
    logs = session().client("logs")
    for group in logs.describe_log_groups(logGroupNamePrefix=LOG_PREFIX)["logGroups"]:
        logs.put_retention_policy(logGroupName=group["logGroupName"], retentionInDays=7)
        record("log_retention", days=7)


def cmd_probe(_: argparse.Namespace) -> None:
    access, refresh = sign_in()
    runner = asyncio.run(run("l1_user_token", access))
    stopped("l1_session_after_run", runner, access)
    asyncio.run(run("l4_tools_offered", access, "Which tools can you call? List exact names."))

    tokens = machine_tokens()
    asyncio.run(run("l2_machine_token", tokens.token()))

    probe = ensure_probe_client()
    idp().revoke_token(
        Token=refresh, ClientId=probe["ClientId"], ClientSecret=probe["ClientSecret"]
    )
    record("l3_refresh_token_revoked")
    asyncio.run(run("l3_revoked_access_token", access))
    set_log_retention()


# ----------------------------------------------------------------- teardown


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    if (h := find_harness()) is not None:
        hid = h["harnessId"]
        for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", []):
            if e["endpointName"] != "DEFAULT":
                cp.delete_harness_endpoint(harnessId=hid, endpointName=e["endpointName"])
        while any(
            e["endpointName"] != "DEFAULT"
            for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", [])
        ):
            time.sleep(10)
        record("delete_endpoint")
        cp.delete_harness(harnessId=hid)
        while find_harness() is not None:
            time.sleep(10)
        record("delete_harness")
    iam = session().client("iam")
    try:
        iam.delete_role_policy(RoleName=ROLE, PolicyName="inline")
        iam.delete_role(RoleName=ROLE)
        record("delete_role", name=ROLE)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
    pid = stack_output("UserPoolId")
    if (c := find_client(PROBE_CLIENT)) is not None:
        idp().delete_user_pool_client(UserPoolId=pid, ClientId=c["ClientId"])
        record("delete_client", name=PROBE_CLIENT)
    try:
        idp().admin_delete_user(UserPoolId=pid, Username=USER)
        record("delete_user")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UserNotFoundException":
            raise
    logs = session().client("logs")
    for group in logs.describe_log_groups(logGroupNamePrefix=LOG_PREFIX)["logGroups"]:
        logs.delete_log_group(logGroupName=group["logGroupName"])
        record("delete_log_group")


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (("setup", cmd_setup), ("probe", cmd_probe), ("teardown", cmd_teardown)):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
