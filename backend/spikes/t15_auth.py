"""Task 15 spike: closing F64 (one harness-accepted token works on every workspace).

Uses a temporary user pool, never the dev pool. Measures:

  Q1  Can the backend's refresh put a workspace claim in the access token, through a
      pre token generation trigger? Do the OAuth scopes survive?
  Q2  Does a harness with `customClaims` refuse another workspace's token?
  Q3  Does a harness without a JWT authorizer (IAM sign-in) run and stop with SigV4, and
      refuse bearer tokens?

Tokens and the temporary password stay in memory. Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t15_auth.py run
    uv run python spikes/t15_auth.py teardown
"""

import argparse
import base64
import io
import json
import re
import secrets
import sys
import time
import uuid
import zipfile
from functools import partial
from typing import Any, Final
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx2
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for
from cordin.domain.compiler import role_policy
from cordin.integrations.agentcore import bearer_client_factory
from t12_knowledge import put_role

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
POOL: Final = "cordin-t15"
FUNCTION: Final = "cordin-t15-pretoken"
TRIGGER_ROLE: Final = "cordin-t15-pretoken"
HARNESS_ROLE: Final = "cordin-t15-harness"
JWT_HARNESS: Final = "cordin_t15_jwt"
IAM_HARNESS: Final = "cordin_t15_iam"
FAMILY: Final = "cordin_t15"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"
CALLBACK: Final = "http://localhost:8000/auth/callback"
SCOPES: Final = ["openid", "email", "profile", "cordin-gateway/invoke"]
CLAIM: Final = "cordin_workspace"
# The trigger adds the claim the caller's client metadata names. It logs no token data.
TRIGGER: Final = """
import json

def handler(event, context):
    metadata = event.get("request", {}).get("clientMetadata") or {}
    print(json.dumps({"source": event.get("triggerSource"), "keys": sorted(metadata)}))
    workspace = metadata.get("cordin_workspace")
    if workspace:
        event["response"] = {"claimsAndScopeOverrideDetails": {"accessTokenGeneration": {
            "claimsToAddOrOverride": {"cordin_workspace": workspace}}}}
    return event
"""


def idp() -> Any:
    return session().client("cognito-idp")


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def error_of(exc: ClientError) -> str:
    return f"{exc.response['Error']['Code']}: {exc.response['Error'].get('Message', '')}"[:300]


def claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    found: dict[str, Any] = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return found


def shown(token: str) -> dict[str, Any]:
    found = claims(token)
    return {"scope": found.get("scope"), CLAIM: found.get(CLAIM)}


# ------------------------------------------------------------------ setup


def create_trigger() -> str:
    logs_arn = f"arn:aws:logs:{REGION}:{account_id()}:log-group:/aws/lambda/{FUNCTION}:*"
    role = put_role(
        TRIGGER_ROLE,
        "lambda.amazonaws.com",
        f"arn:aws:lambda:{REGION}:{account_id()}:function:{FUNCTION}",
        [
            {
                "Effect": "Allow",
                "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                "Resource": logs_arn,
            }
        ],
    )
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("handler.py", TRIGGER)
    functions = session().client("lambda")
    deadline = time.monotonic() + 120
    while True:
        try:
            made = functions.create_function(
                FunctionName=FUNCTION,
                Runtime="python3.12",
                Role=role,
                Handler="handler.handler",
                Code={"ZipFile": code.getvalue()},
                Timeout=5,
            )
            break
        except ClientError as exc:  # a new role is not usable at once
            if time.monotonic() > deadline:
                raise
            if exc.response["Error"]["Code"] != "InvalidParameterValueException":
                raise
            time.sleep(10)
    functions.get_waiter("function_active_v2").wait(FunctionName=FUNCTION)
    return str(made["FunctionArn"])


def create_pool(trigger_arn: str) -> dict[str, str]:
    pool = idp().create_user_pool(
        PoolName=POOL,
        UserPoolTier="ESSENTIALS",
        LambdaConfig={
            "PreTokenGenerationConfig": {"LambdaVersion": "V2_0", "LambdaArn": trigger_arn}
        },
    )["UserPool"]
    session().client("lambda").add_permission(
        FunctionName=FUNCTION,
        StatementId="cognito",
        Action="lambda:InvokeFunction",
        Principal="cognito-idp.amazonaws.com",
        SourceArn=pool["Arn"],
    )
    prefix = f"cordin-t15-{secrets.token_hex(4)}"
    idp().create_user_pool_domain(Domain=prefix, UserPoolId=pool["Id"], ManagedLoginVersion=1)
    idp().create_resource_server(
        UserPoolId=pool["Id"],
        Identifier="cordin-gateway",
        Name="cordin-gateway",
        Scopes=[{"ScopeName": "invoke", "ScopeDescription": "invoke"}],
    )
    client = idp().create_user_pool_client(
        UserPoolId=pool["Id"],
        ClientName="bff",
        GenerateSecret=True,
        AllowedOAuthFlows=["code"],
        AllowedOAuthFlowsUserPoolClient=True,
        AllowedOAuthScopes=SCOPES,
        CallbackURLs=[CALLBACK],
        SupportedIdentityProviders=["COGNITO"],
        ExplicitAuthFlows=["ALLOW_CUSTOM_AUTH"],
        RefreshTokenRotation={"Feature": "ENABLED", "RetryGracePeriodSeconds": 30},
        EnableTokenRevocation=True,
    )["UserPoolClient"]
    return {
        "pool": pool["Id"],
        "client": client["ClientId"],
        "secret": client["ClientSecret"],
        "base": f"https://{prefix}.auth.{REGION}.amazoncognito.com",
    }


# ------------------------------------------------------------------ sign in and refresh


def token_request(env: dict[str, str], form: dict[str, str]) -> dict[str, Any]:
    response = httpx2.post(
        f"{env['base']}/oauth2/token",
        data=form,
        auth=(env["client"], env["secret"]),
        timeout=30,
    )
    body: dict[str, Any] = response.json()
    if response.status_code != 200:
        raise RuntimeError(f"token endpoint {response.status_code}: {body.get('error')}")
    return body


def sign_in(env: dict[str, str]) -> dict[str, Any]:
    """The authorization code flow through the classic hosted sign-in page."""
    username, password = "spike@example.com", f"Aa1!{secrets.token_urlsafe(24)}"
    idp().admin_create_user(UserPoolId=env["pool"], Username=username, MessageAction="SUPPRESS")
    idp().admin_set_user_password(
        UserPoolId=env["pool"], Username=username, Password=password, Permanent=True
    )
    with httpx2.Client(follow_redirects=False, timeout=30) as browser:
        query = {
            "response_type": "code",
            "client_id": env["client"],
            "redirect_uri": CALLBACK,
            "scope": " ".join(SCOPES),
            "state": secrets.token_urlsafe(8),
        }
        first = browser.get(f"{env['base']}/oauth2/authorize", params=query)
        login_url = urljoin(env["base"], first.headers["location"])
        deadline = time.monotonic() + 120
        while (page := browser.get(login_url)).status_code != 200:  # a new domain takes a moment
            if time.monotonic() > deadline:
                raise RuntimeError(f"sign-in page {page.status_code}")
            time.sleep(10)
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text)
        if csrf is None:
            raise RuntimeError("no sign-in form")
        done = browser.post(
            login_url,
            data={"_csrf": csrf.group(1), "username": username, "password": password},
        )
        code = parse_qs(urlsplit(done.headers["location"]).query)["code"][0]
    return token_request(
        env, {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK}
    )


def refreshes(env: dict[str, str], signed_in: dict[str, Any]) -> dict[str, str]:
    """Access tokens by workspace claim: 'ws-a', 'ws-b' and 'none'."""
    tokens: dict[str, str] = {"none": signed_in["access_token"]}
    record("auth_sign_in", **shown(signed_in["access_token"]))
    refresh = signed_in["refresh_token"]

    def endpoint(label: str, workspace: str | None) -> None:
        nonlocal refresh
        form = {"grant_type": "refresh_token", "refresh_token": refresh}
        if workspace:
            form["aws_client_metadata"] = json.dumps({CLAIM: workspace})
        started = time.monotonic()
        body = token_request(env, form)
        refresh = body.get("refresh_token", refresh)
        record(
            label,
            asked=workspace,
            seconds=round(time.monotonic() - started, 2),
            rotated="refresh_token" in body,
            **shown(body["access_token"]),
        )
        if claims(body["access_token"]).get(CLAIM) == workspace and workspace:
            tokens[workspace] = body["access_token"]

    def api(label: str, workspace: str) -> None:
        nonlocal refresh
        started = time.monotonic()
        try:
            result = idp().get_tokens_from_refresh_token(
                RefreshToken=refresh,
                ClientId=env["client"],
                ClientSecret=env["secret"],
                ClientMetadata={CLAIM: workspace},
            )["AuthenticationResult"]
        except ClientError as exc:
            record(label, asked=workspace, error=error_of(exc))
            return
        refresh = result.get("RefreshToken", refresh)
        record(
            label,
            asked=workspace,
            seconds=round(time.monotonic() - started, 2),
            rotated="RefreshToken" in result,
            **shown(result["AccessToken"]),
        )
        if claims(result["AccessToken"]).get(CLAIM) == workspace:
            tokens[workspace] = result["AccessToken"]

    endpoint("auth_refresh_endpoint", "ws-a")
    api("auth_refresh_api", "ws-b")
    endpoint("auth_refresh_without_metadata", None)
    api("auth_refresh_api_again", "ws-a")
    return tokens


# ------------------------------------------------------------------ harnesses


def harness_of(harness_id: str) -> dict[str, Any]:
    found: dict[str, Any] = control().get_harness(harnessId=harness_id)["harness"]
    return found


def create_harnesses(env: dict[str, str]) -> dict[str, str]:
    policy = role_policy(
        region=REGION, account=account_id(), model_ids=[MODEL], harness_family=FAMILY
    )
    role = put_role(
        HARNESS_ROLE,
        "bedrock-agentcore.amazonaws.com",
        f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:*",
        policy["Statement"],
    )
    time.sleep(30)
    issuer = f"https://cognito-idp.{REGION}.amazonaws.com/{env['pool']}"
    authorizer = {
        "customJWTAuthorizer": {
            "discoveryUrl": f"{issuer}/.well-known/openid-configuration",
            "allowedClients": [env["client"]],
            "customClaims": [
                {
                    "inboundTokenClaimName": CLAIM,
                    "inboundTokenClaimValueType": "STRING",
                    "authorizingClaimMatchValue": {
                        "claimMatchOperator": "EQUALS",
                        "claimMatchValue": {"matchValueString": "ws-a"},
                    },
                }
            ],
        }
    }
    arns: dict[str, str] = {}
    for name, extra in ((JWT_HARNESS, {"authorizerConfiguration": authorizer}), (IAM_HARNESS, {})):
        deadline = time.monotonic() + 120
        while True:
            try:
                made = control().create_harness(
                    harnessName=name,
                    executionRoleArn=role,
                    model={"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 100}},
                    systemPrompt=[{"text": "Answer in one short sentence."}],
                    memory={"disabled": {}},
                    maxIterations=2,
                    timeoutSeconds=60,
                    environment={
                        "agentCoreRuntimeEnvironment": {
                            "lifecycleConfiguration": {
                                "idleRuntimeSessionTimeout": 60,
                                "maxLifetime": 900,
                            }
                        }
                    },
                    tags={"project": "cordin-ai", "purpose": "t15-spike"},
                    **extra,
                )["harness"]
                break
            except ClientError as exc:
                if time.monotonic() > deadline:
                    raise
                if exc.response["Error"]["Code"] != "ValidationException":
                    raise
                time.sleep(15)
        status, seconds, final = wait_for(partial(harness_of, made["harnessId"]), name)
        record("auth_harness", name=name, status=status, seconds=seconds)
        if status != "READY":
            raise RuntimeError(f"{name} is {status}: {final.get('failureReason')}")
        arns[name] = str(final["arn"])
    return arns


def call(client: Any, label: str, arn: str, *, stop: bool = True) -> None:
    session_id = f"t15-{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}"
    text, invoke_error, stop_error = "", None, None
    try:
        stream = client.invoke_harness(
            harnessArn=arn,
            qualifier="DEFAULT",
            runtimeSessionId=session_id,
            messages=[{"role": "user", "content": [{"text": "Say hello."}]}],
        )["stream"]
        for event in stream:
            text += event.get("contentBlockDelta", {}).get("delta", {}).get("text", "")
    except ClientError as exc:
        invoke_error = error_of(exc)
    if stop and invoke_error is None:
        try:
            client.stop_runtime_session(
                agentRuntimeArn=arn, qualifier="DEFAULT", runtimeSessionId=session_id
            )
        except ClientError as exc:
            stop_error = error_of(exc)
    record(label, answered=bool(text.strip()), invoke_error=invoke_error, stop_error=stop_error)


def harness_cases(arns: dict[str, str], tokens: dict[str, str]) -> None:
    bearer = bearer_client_factory(REGION)
    signed = session().client("bedrock-agentcore")
    for workspace, token in sorted(tokens.items()):
        call(bearer(token), f"auth_jwt_harness_claim_{workspace}", arns[JWT_HARNESS])
    call(signed, "auth_jwt_harness_sigv4", arns[JWT_HARNESS])
    call(signed, "auth_iam_harness_sigv4", arns[IAM_HARNESS])
    if "ws-a" in tokens:
        call(bearer(tokens["ws-a"]), "auth_iam_harness_bearer", arns[IAM_HARNESS])


def trigger_log() -> None:
    logs = session().client("logs")
    try:
        events = logs.filter_log_events(
            logGroupName=f"/aws/lambda/{FUNCTION}", filterPattern='"source"'
        )["events"]
    except ClientError as exc:
        record("auth_trigger_log", error=error_of(exc))
        return
    record("auth_trigger_log", calls=[json.loads(e["message"]) for e in events])


# ------------------------------------------------------------------ teardown


def attempt(label: str, action: Any) -> None:
    try:
        action()
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code not in ("ResourceNotFoundException", "NoSuchEntity", "NoSuchEntityException"):
            record("auth_teardown_failed", resource=label, error=error_of(exc))


def our_harnesses() -> list[dict[str, Any]]:
    found = control().list_harnesses().get("harnesses", [])
    return [h for h in found if h["harnessName"] in (JWT_HARNESS, IAM_HARNESS)]


def our_pools() -> list[str]:
    return [p["Id"] for p in idp().list_user_pools(MaxResults=60)["UserPools"] if p["Name"] == POOL]


def teardown() -> None:
    for harness in our_harnesses():
        attempt("harness", partial(control().delete_harness, harnessId=harness["harnessId"]))
    deadline = time.monotonic() + 600
    while our_harnesses() and time.monotonic() < deadline:
        time.sleep(15)
    logs = session().client("logs")
    for prefix in (f"/aws/bedrock-agentcore/runtimes/harness_{FAMILY}", f"/aws/lambda/{FUNCTION}"):
        for group in logs.describe_log_groups(logGroupNamePrefix=prefix)["logGroups"]:
            attempt(
                "log group",
                partial(logs.delete_log_group, logGroupName=group["logGroupName"]),
            )
    for pool in our_pools():
        domain = idp().describe_user_pool(UserPoolId=pool)["UserPool"].get("Domain")
        if domain:
            attempt(
                "domain", partial(idp().delete_user_pool_domain, Domain=domain, UserPoolId=pool)
            )
        attempt("pool", partial(idp().delete_user_pool, UserPoolId=pool))
    attempt(
        "function",
        partial(session().client("lambda").delete_function, FunctionName=FUNCTION),
    )
    iam = session().client("iam")
    for role in (TRIGGER_ROLE, HARNESS_ROLE):
        attempt("policy", partial(iam.delete_role_policy, RoleName=role, PolicyName="inline"))
        attempt("role", partial(iam.delete_role, RoleName=role))
    record("auth_left_over", harnesses=len(our_harnesses()), pools=len(our_pools()))


def cmd_run(_: argparse.Namespace) -> None:
    if our_harnesses() or our_pools():
        sys.exit("leftovers from an earlier run; run teardown first")
    try:
        env = create_pool(create_trigger())
        tokens = refreshes(env, sign_in(env))
        arns = create_harnesses(env)
        # The tokens live an hour by default; the harnesses take a few minutes.
        harness_cases(arns, tokens)
        time.sleep(20)
        trigger_log()
    finally:
        teardown()
    print(json.dumps({"done": True}))


def cmd_teardown(_: argparse.Namespace) -> None:
    teardown()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
