"""Task 15b spike: can a pre sign-up trigger keep sign-up to invited emails?

Uses a temporary user pool set up like the dev pool (email sign-in, Google's email mapped to
`custom:google_email` only), never the dev pool. Checks:
  - password sign-up: an uninvited email is refused, an invited one accepted;
  - a password sign-up cannot get in by naming an invited `custom:google_email`;
  - Google: what the trigger receives, a refusal (no user left behind), then acceptance;
  - a returning Google user does not reach the trigger again.

Google's client secret goes from Secrets Manager to the temporary pool in memory. The
owner's email is never printed or stored: the trigger logs its hash, and the hash is what
gets invited. Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python -u spikes/t15b_invite.py run        # waits for one browser sign-in
    uv run python spikes/t15b_invite.py teardown

First add the temporary pool's `/oauth2/idpresponse` address (see REDIRECT_URI) to the
Google OAuth client's redirect URIs, and remove it afterwards.
"""

import argparse
import base64
import hashlib
import hmac
import io
import json
import secrets
import sys
import time
import zipfile
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Final
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock
from t12_knowledge import put_role

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
NAME: Final = "cordin-t15b-invite"
LOG_GROUP: Final = f"/aws/lambda/{NAME}"
DOMAIN: Final = "cordin-t15b-spike"
BASE: Final = f"https://{DOMAIN}.auth.{REGION}.amazoncognito.com"
REDIRECT_URI: Final = f"{BASE}/oauth2/idpresponse"
PORT: Final = 8765
CALLBACK: Final = f"http://localhost:{PORT}/callback"
GOOGLE_SECRET: Final = "cordin/dev/google-oauth"  # noqa: S105 (the secret's name)
INVITED: Final = "friend@example.com"
WAIT_MINUTES: Final = 30
# Which attribute holds the email depends on who is signing up. A password sign-up is never
# judged by `custom:google_email`, which its caller could set to someone else's address.
TRIGGER: Final = """
import hashlib
import json
import os

EMAIL_ATTRIBUTE = {
    "PreSignUp_SignUp": "email",
    "PreSignUp_ExternalProvider": "custom:google_email",
}

def handler(event, context):
    source = event["triggerSource"]
    attributes = event["request"]["userAttributes"]
    email = attributes.get(EMAIL_ATTRIBUTE.get(source, ""), "").strip().lower()
    digest = hashlib.sha256(email.encode()).hexdigest() if email else None
    invited = digest in os.environ["ALLOWED"].split(",")
    allowed = source == "PreSignUp_AdminCreateUser" or invited
    name = event.get("userName", "")
    print(json.dumps({
        "source": source,
        "provider": name.split("_")[0] if "_" in name else None,
        "attributes": sorted(attributes),
        "email_hash": digest,
        "allowed": allowed,
    }))
    if not allowed:
        raise Exception("Sign-up is by invitation only.")
    return event
"""


def idp() -> Any:
    return session().client("cognito-idp")


def functions() -> Any:
    return session().client("lambda")


def digest_of(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


# ------------------------------------------------------------------ setup


def create_trigger() -> str:
    logs_arn = f"arn:aws:logs:{REGION}:{account_id()}:log-group:{LOG_GROUP}:*"
    role = put_role(
        NAME,
        "lambda.amazonaws.com",
        f"arn:aws:lambda:{REGION}:{account_id()}:function:{NAME}",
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
    deadline = time.monotonic() + 120
    while True:
        try:
            made = functions().create_function(
                FunctionName=NAME,
                Runtime="python3.12",
                Architectures=["arm64"],
                Role=role,
                Handler="handler.handler",
                Code={"ZipFile": code.getvalue()},
                Timeout=5,
                MemorySize=256,
                Environment={"Variables": {"ALLOWED": digest_of(INVITED)}},
            )
            break
        except ClientError as exc:  # a new role is not usable at once
            if time.monotonic() > deadline:
                raise
            if exc.response["Error"]["Code"] != "InvalidParameterValueException":
                raise
            time.sleep(10)
    functions().get_waiter("function_active_v2").wait(FunctionName=NAME)
    return str(made["FunctionArn"])


def invite(hashes: list[str]) -> None:
    functions().update_function_configuration(
        FunctionName=NAME, Environment={"Variables": {"ALLOWED": ",".join(hashes)}}
    )
    functions().get_waiter("function_updated_v2").wait(FunctionName=NAME)


def create_pool(trigger_arn: str) -> dict[str, str]:
    pool = idp().create_user_pool(
        PoolName=NAME,
        UserPoolTier="ESSENTIALS",
        UsernameAttributes=["email"],
        UsernameConfiguration={"CaseSensitive": False},
        Schema=[
            {
                "Name": "google_email",
                "AttributeDataType": "String",
                "Mutable": True,
                "StringAttributeConstraints": {"MinLength": "3", "MaxLength": "256"},
            }
        ],
        LambdaConfig={"PreSignUp": trigger_arn},
    )["UserPool"]
    functions().add_permission(
        FunctionName=NAME,
        StatementId="cognito",
        Action="lambda:InvokeFunction",
        Principal="cognito-idp.amazonaws.com",
        SourceArn=pool["Arn"],
    )
    idp().create_user_pool_domain(Domain=DOMAIN, UserPoolId=pool["Id"], ManagedLoginVersion=1)
    google = json.loads(
        session().client("secretsmanager").get_secret_value(SecretId=GOOGLE_SECRET)["SecretString"]
    )
    idp().create_identity_provider(
        UserPoolId=pool["Id"],
        ProviderName="Google",
        ProviderType="Google",
        ProviderDetails={
            "client_id": google["client_id"],
            "client_secret": google["client_secret"],
            "authorize_scopes": "openid email profile",
        },
        AttributeMapping={"custom:google_email": "email"},
    )
    attributes = ["email", "name", "custom:google_email"]
    client = idp().create_user_pool_client(
        UserPoolId=pool["Id"],
        ClientName="bff",
        GenerateSecret=True,
        AllowedOAuthFlows=["code"],
        AllowedOAuthFlowsUserPoolClient=True,
        AllowedOAuthScopes=["openid", "email", "profile"],
        CallbackURLs=[CALLBACK],
        SupportedIdentityProviders=["COGNITO", "Google"],
        ExplicitAuthFlows=["ALLOW_CUSTOM_AUTH"],
        ReadAttributes=attributes,
        WriteAttributes=attributes,
    )["UserPoolClient"]
    return {"pool": pool["Id"], "client": client["ClientId"], "secret": client["ClientSecret"]}


# ------------------------------------------------------------------ what happened


def trigger_calls() -> list[dict[str, Any]]:
    try:
        pages = (
            session()
            .client("logs")
            .get_paginator("filter_log_events")
            .paginate(logGroupName=LOG_GROUP)
        )
        events = sorted(
            (event for page in pages for event in page["events"]), key=lambda e: e["timestamp"]
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        return []
    return [
        json.loads(event["message"]) for event in events if event["message"].startswith('{"source"')
    ]


def wait_for_calls(count: int) -> list[dict[str, Any]]:
    """Logs arrive a few seconds late."""
    deadline = time.monotonic() + 90
    while len(found := trigger_calls()) < count and time.monotonic() < deadline:
        time.sleep(5)
    return found


def without_hash(call: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in call.items() if key != "email_hash"}


def users(env: dict[str, str]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = idp().list_users(UserPoolId=env["pool"])["Users"]
    return found


def google_users(env: dict[str, str]) -> int:
    return sum(user["UserStatus"] == "EXTERNAL_PROVIDER" for user in users(env))


# ------------------------------------------------------------------ password sign-up


def password_cases(env: dict[str, str]) -> None:
    def sign_up(label: str, username: str, attributes: dict[str, str]) -> None:
        keyed = hmac.new(env["secret"].encode(), (username + env["client"]).encode(), "sha256")
        try:
            idp().sign_up(
                ClientId=env["client"],
                SecretHash=base64.b64encode(keyed.digest()).decode(),
                Username=username,
                Password=f"Aa1!{secrets.token_urlsafe(24)}",
                UserAttributes=[{"Name": k, "Value": v} for k, v in attributes.items()],
            )
            outcome = "accepted"
        except ClientError as exc:
            outcome = f"{exc.response['Error']['Code']}: {exc.response['Error'].get('Message')}"
        record("invite_password_sign_up", case=label, outcome=outcome[:200])

    sign_up("uninvited", "stranger@example.com", {"email": "stranger@example.com"})
    sign_up(
        "uninvited_naming_an_invited_google_email",
        "other@example.com",
        {"email": "other@example.com", "custom:google_email": INVITED},
    )
    sign_up("invited_without_an_email_attribute", INVITED.upper(), {})
    idp().admin_create_user(
        UserPoolId=env["pool"], Username="made@example.com", MessageAction="SUPPRESS"
    )
    record("invite_admin_create_user", outcome="accepted")
    for call in wait_for_calls(4):
        record("invite_trigger_call", **without_hash(call))
    record("invite_users_after_password_cases", users=len(users(env)))


# ------------------------------------------------------------------ Google


class Browser:
    """The three visits of one browser: refused, accepted, then back with no invitation."""

    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.state = secrets.token_urlsafe(16)
        self.visit = 0
        self.done = False
        self.calls_before = len(trigger_calls())

    def url(self) -> str:
        query = {
            "response_type": "code",
            "client_id": self.env["client"],
            "redirect_uri": CALLBACK,
            "scope": "openid email profile",
            "identity_provider": "Google",
            "state": self.state,
        }
        return f"{BASE}/oauth2/authorize?{urlencode(query)}"

    def arrived(self, query: dict[str, str]) -> str | None:
        """Where to send the browser next; None when there is nothing more to do."""
        self.visit += 1
        refused = "code" not in query
        calls = wait_for_calls(self.calls_before + min(self.visit, 2))[self.calls_before :]
        record(
            "invite_google_visit",
            visit=self.visit,
            refused=refused,
            error=query.get("error"),
            error_description=query.get("error_description", "")[:200] or None,
            trigger_calls=len(calls),
            google_users=google_users(self.env),
        )
        if self.visit == 1:
            for call in calls:
                record("invite_trigger_call", **without_hash(call))
            if not refused or not calls or not calls[-1]["email_hash"]:
                return None  # not what was expected: stop and look
            invite([digest_of(INVITED), calls[-1]["email_hash"]])
            return self.url()
        if self.visit == 2 and not refused:
            for user in users(self.env):
                if user["UserStatus"] == "EXTERNAL_PROVIDER":
                    record(
                        "invite_google_user",
                        attributes=sorted(a["Name"] for a in user["Attributes"]),
                    )
            invite([digest_of(INVITED)])  # the owner's invitation is withdrawn
            return self.url()
        return None


def wait_for_browser(env: dict[str, str]) -> None:
    browser = Browser(env)
    failures: list[Exception] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(parts.query).items()}
            if parts.path != "/callback" or query.get("state") != browser.state:
                self.send_error(404)
                return
            try:
                onward = browser.arrived(query)
            except Exception as exc:  # noqa: BLE001 (re-raised below, so the teardown runs now)
                failures.append(exc)
                self.send_error(500)
                return
            if onward:
                self.send_response(302)
                self.send_header("Location", onward)
                self.end_headers()
                return
            browser.done = True
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab.")

        def log_message(self, format: str, *args: Any) -> None:  # keeps codes out of output
            return

    deadline = time.monotonic() + 180
    while httpx2.get(browser.url(), timeout=30).status_code != 302:  # a new domain takes a moment
        if time.monotonic() > deadline:
            raise RuntimeError("the sign-in domain did not come up")
        time.sleep(10)
    with HTTPServer(("127.0.0.1", PORT), Handler) as server:
        server.timeout = 5
        print("OPEN", browser.url(), flush=True)
        deadline = time.monotonic() + WAIT_MINUTES * 60
        while not (browser.done or failures) and time.monotonic() < deadline:
            server.handle_request()
    record("invite_google_finished", completed=browser.done, visits=browser.visit)
    if failures:
        raise failures[0]


# ------------------------------------------------------------------ teardown


def attempt(label: str, action: Any) -> None:
    try:
        action()
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code not in ("ResourceNotFoundException", "NoSuchEntity", "NoSuchEntityException"):
            record("invite_teardown_failed", resource=label, error=code)


def our_pools() -> list[str]:
    return [p["Id"] for p in idp().list_user_pools(MaxResults=60)["UserPools"] if p["Name"] == NAME]


def teardown() -> None:
    for pool in our_pools():
        domain = idp().describe_user_pool(UserPoolId=pool)["UserPool"].get("Domain")
        if domain:
            attempt(
                "domain", partial(idp().delete_user_pool_domain, Domain=domain, UserPoolId=pool)
            )
        attempt("pool", partial(idp().delete_user_pool, UserPoolId=pool))
    attempt("function", partial(functions().delete_function, FunctionName=NAME))
    attempt("log group", partial(session().client("logs").delete_log_group, logGroupName=LOG_GROUP))
    iam = session().client("iam")
    attempt("policy", partial(iam.delete_role_policy, RoleName=NAME, PolicyName="inline"))
    attempt("role", partial(iam.delete_role, RoleName=NAME))
    record("invite_left_over", pools=len(our_pools()))


def cmd_run(_: argparse.Namespace) -> None:
    if our_pools():
        sys.exit("leftovers from an earlier run; run teardown first")
    try:
        env = create_pool(create_trigger())
        password_cases(env)
        wait_for_browser(env)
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
