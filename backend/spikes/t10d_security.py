"""Task 10d live test: acceptance gate 2 on a harness the product built.

R2a ran the bypass matrix against a hand-made harness. This repeats it against one that
`PublishingService` built, with the product's own settings (allowed clients, per-agent
role, endpoints), and checks the Task 10d changes live:
- the tool filter no longer sets a `baggage` header, on either gateway;
- the backend's IAM user is denied both command APIs (`cordin-dev-backend-denies`).

Members A and B sign in in a browser against the local backend, as in Task 10b.

  setup     in A's workspace: turn GitHub on, add an httpbin connector (shared gateway,
            `getHeaders`), create an agent with both tools and publish it (~9 minutes).
  probe     the checks below; one JSON line each in docs/research/task-10d.
  claims --label before|after
            review finding 8: the claims of an exchanged token for A and of a
            client-credentials token from the same client, and what each may list on
            the per-user gateway (before and after the Cedar change).
  teardown  delete the agent and the connector, turn GitHub off (~9 minutes).

Checks (`probe`):
  product runs (A): GitHub returns A's login (per-user gateway); getHeaders succeeds
    (shared gateway) and shows which Baggage reached httpbin.
  direct harness calls, outside the product:
    A's access token, new session (control: BFF tokens are harness-accepted, which is
      why the backend never hands them out); A's token with a broken signature; an
      unsigned token naming A; no token; SigV4 as the backend's IAM user; the invoker's
      machine token (control: API key runs).
    B's token on A's session (session pinning).
  command API on A's session: B's token; SigV4 as the backend's IAM user (IAM deny);
    A's own token (R2a F3: expected to run; `echo` only).
  per-user gateway with A's BFF token (must be 403); an API key run of this agent (409).

Tokens are never printed or recorded.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/auth_env.py --agentcore | Invoke-Expression
    $env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
    uv run python spikes/t10d_security.py setup
"""

import argparse
import asyncio
import base64
import json
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

from _common import REPO, Recorder, account_id, single_instance_lock
from t10b_consent import App

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cordin.domain.agents import AgentSpec
from cordin.domain.workspaces import Role
from cordin.main import build_machine_tokens
from cordin.repositories.sessions import Session
from cordin.runners.events import ConsentRequired, RunError, TextDelta, ToolCall, ToolResult
from cordin.runners.harness import HarnessTarget, invoke_request
from cordin.services.runs import UserToolsNeedMemberError

RESULTS: Final = REPO / "docs" / "research" / "task-10d"
STATE: Final = RESULTS / ".state"
record = Recorder(RESULTS)
REGION: Final = "us-east-1"

HEADERS_DOC: Final = {
    "openapi": "3.0.3",
    "info": {"title": "httpbin.org", "version": "1"},
    "servers": [{"url": "https://httpbin.org"}],
    "paths": {
        "/headers": {
            "get": {
                "operationId": "getHeaders",
                "summary": "Returns the request's HTTP headers as JSON",
                "responses": {
                    "200": {
                        "description": "headers",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "headers": {
                                            "type": "object",
                                            "properties": {
                                                "Baggage": {"type": "string"},
                                                "Traceparent": {"type": "string"},
                                            },
                                        }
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


def spec(connector_id: str) -> dict[str, Any]:
    return {
        "name": "t10d probe",
        "instructions": (
            "You test tools. Do exactly what the user asks, call each tool at most once, "
            "and reply in as few words as possible."
        ),
        "model": {
            "provider": "bedrock",
            "model_id": "us.amazon.nova-2-lite-v1:0",
            "inference": {"max_tokens": 400},
        },
        "limits": {"max_iterations": 3, "max_tokens_per_run": 8000, "timeout_seconds": 90},
        "tools": [
            {"catalog": "github", "operations": ["getAuthenticatedUser"]},
            {"connector_id": connector_id, "operations": ["getHeaders"]},
        ],
    }


def state() -> dict[str, Any]:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save(**fields: Any) -> None:
    STATE.write_text(json.dumps({**state(), **fields}), encoding="utf-8")


# ----------------------------------------------------------------- setup


def cmd_setup(_: argparse.Namespace) -> None:
    app = App()
    a, _b = app.members()
    ws = a.tenant_id
    save(workspace=ws, a=a.user_sub)
    app.catalog.enable(ws, "github", actor=a.user_sub)
    save(github=True)
    connector = app.connectors.create(
        ws,
        name="t10d httpbin",
        description="",
        document=HEADERS_DOC,
        auth=None,
        api_key=None,
        actor=a.user_sub,
    )
    save(connector=connector.id)
    agent = app.agents.create(ws, AgentSpec.model_validate(spec(connector.id)))
    save(agent=agent.id)
    app.publishing.create_version(ws, agent.id, expected_revision=1, actor=a.user_sub)
    started = time.monotonic()
    d = app.publishing.publish(ws, agent.id, 1, actor=a.user_sub)
    m = d.manifest
    if m is None or m.harness_arn is None:
        sys.exit(f"publish ended {d.state.value} without a harness")
    save(harness_arn=m.harness_arn, endpoint=m.endpoint or d.endpoint)
    record(
        "published",
        state=d.state.value,
        seconds=round(time.monotonic() - started, 1),
        endpoint=m.endpoint or d.endpoint,
        user_gateway=bool(m.user_gateway_arn),
        tool_policy=bool(m.tool_policy_id),
    )


# ----------------------------------------------------------------- direct calls


@dataclass
class Outcome:
    ok: bool
    detail: dict[str, Any]


def bearer_client(token: str | None) -> Any:
    """A data-plane client that sends only `Authorization: Bearer` (or nothing)."""
    client = boto3.session.Session(region_name=REGION).client(
        "bedrock-agentcore",
        config=Config(signature_version=UNSIGNED, read_timeout=120, retries={"max_attempts": 1}),
    )
    if token is not None:

        def add_bearer(request: Any, **_: Any) -> None:
            request.headers["Authorization"] = f"Bearer {token}"

        client.meta.events.register("before-send.bedrock-agentcore", add_bearer)
    return client


def sigv4_client() -> Any:
    """Signed with the backend's own IAM identity (the profile's user)."""
    return boto3.session.Session(region_name=REGION).client(
        "bedrock-agentcore", config=Config(read_timeout=120, retries={"max_attempts": 1})
    )


def attempt(fn: Any) -> Outcome:
    """Run a call and drain its stream. Records error codes and stream event kinds, and
    for commands only the exit status; never output text, which could hold secrets."""
    try:
        resp = fn()
        kinds: set[str] = set()
        exit_status: str | None = None
        for event in resp.get("stream", []):
            (kind,) = event.keys()
            kinds.add(kind)
            if kind == "chunk" and "contentStop" in event[kind]:
                stop = event[kind]["contentStop"]
                exit_status = f"exit={stop.get('exitCode')} status={stop.get('status')}"
            if kind.endswith("Exception") or kind.endswith("Error"):
                return Outcome(False, {"stream_error": kind})
        detail: dict[str, Any] = {"events": sorted(kinds)}
        if exit_status is not None:
            detail["command"] = exit_status
        return Outcome(True, detail)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        return Outcome(
            False,
            {
                "code": err.get("Code"),
                "http": exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
                "message": str(err.get("Message", ""))[:160],
            },
        )


def expect(name: str, outcome: Outcome, *, want_ok: bool) -> None:
    record(
        "check",
        name=name,
        expected="allowed" if want_ok else "rejected",
        result="allowed" if outcome.ok else "rejected",
        matches=outcome.ok == want_ok,
        **outcome.detail,
    )


def invoke(client: Any, target: HarnessTarget, sid: str) -> Outcome:
    request = invoke_request(target, sid, "Reply with the word OK and call no tools.")
    return attempt(lambda: client.invoke_harness(**request))


def command(client: Any, target: HarnessTarget, sid: str) -> Outcome:
    return attempt(
        lambda: client.invoke_agent_runtime_command(
            agentRuntimeArn=target.harness_arn,
            qualifier=target.endpoint,
            runtimeSessionId=sid,
            body={"command": "echo cordin-probe", "timeout": 10},
        )
    )


def broken_signature(token: str) -> str:
    head, body, sig = token.split(".")
    return f"{head}.{body}.{('A' if sig[0] != 'A' else 'B') + sig[1:]}"


def unsigned_naming(sub: str) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part({'sub': sub})}.Zm9yZ2Vk"


def new_session() -> str:
    return f"cordin-t10d-{uuid.uuid4().hex}"  # 44 characters; the API needs 33-100


# ----------------------------------------------------------------- product runs


async def product_run(app: App, member: Session, message: str) -> dict[str, Any]:
    s = state()
    prepared = await app.runs.prepare_invoke(
        s["workspace"],
        member.user_sub,
        s["agent"],
        lambda: app.auth.fresh_access_token(member),
        as_member=True,
    )
    calls: list[str] = []
    previews: list[str] = []
    consent = False
    error: str | None = None
    text = ""
    async for event in app.runs.stream(prepared, message):
        if isinstance(event, TextDelta):
            text += event.text
        elif isinstance(event, ToolCall):
            calls.append(event.name)
        elif isinstance(event, ToolResult):
            calls.append(f"result:{event.status}")
            previews.append(event.preview)
        elif isinstance(event, ConsentRequired):
            consent = True
        elif isinstance(event, RunError):
            error = event.code
    return {"calls": calls, "previews": previews, "consent": consent, "error": error}


def headers_seen(previews: list[str]) -> dict[str, Any]:
    for p in previews:
        try:
            found = json.loads(p).get("headers")
        except (ValueError, AttributeError):
            continue
        if isinstance(found, dict):
            return found
    return {}


def gateway_url() -> str:
    cfn = boto3.client("cloudformation", region_name=REGION)
    stack = cfn.describe_stacks(StackName="cordin-dev-user-tools")["Stacks"][0]
    return next(
        o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "UserToolsGatewayUrl"
    )


# ----------------------------------------------------------------- probe


def cmd_probe(_: argparse.Namespace) -> None:
    import httpx2

    app = App()
    a, b = app.members()
    if b is None:
        sys.exit("member B has not signed in")
    s = state()
    if "harness_arn" not in s:
        sys.exit("run setup first")
    target = HarnessTarget(harness_arn=s["harness_arn"], endpoint=s["endpoint"])

    # Product runs: both gateways still work with no interceptor headers.
    gh = asyncio.run(product_run(app, a, "Who am I on GitHub? Call getAuthenticatedUser."))
    record(
        "product_github",
        tool_events=gh["calls"],
        login_returned=any('"login"' in p for p in gh["previews"]),
        consent_required=gh["consent"],
        error=gh["error"],
    )
    hd = asyncio.run(product_run(app, a, "Call getHeaders once, then reply OK."))
    seen = headers_seen(hd["previews"])
    baggage = str(seen.get("Baggage", ""))
    record(
        "product_shared_gateway",
        tool_events=hd["calls"],
        error=hd["error"],
        baggage_present=bool(baggage),
        baggage_has_cordin_value="cordin=1" in baggage,
        baggage_has_account=account_id() in baggage,
        traceparent_present="Traceparent" in seen,
    )

    # Direct harness calls.
    a_token = app.auth.fresh_access_token(a)
    b_token = app.auth.fresh_access_token(b)
    a_session = new_session()
    expect(
        "A's token, new session", invoke(bearer_client(a_token), target, a_session), want_ok=True
    )
    expect(
        "A's token, broken signature",
        invoke(bearer_client(broken_signature(a_token)), target, new_session()),
        want_ok=False,
    )
    expect(
        "unsigned token naming A",
        invoke(bearer_client(unsigned_naming(a.user_sub)), target, new_session()),
        want_ok=False,
    )
    expect("no token", invoke(bearer_client(None), target, new_session()), want_ok=False)
    expect(
        "SigV4 as the backend's IAM user",
        invoke(sigv4_client(), target, new_session()),
        want_ok=False,
    )
    machine = build_machine_tokens(app.cfg).token()
    expect(
        "invoker machine token, new session",
        invoke(bearer_client(machine), target, new_session()),
        want_ok=True,
    )
    expect(
        "B's token on A's session", invoke(bearer_client(b_token), target, a_session), want_ok=False
    )

    # Command API on A's session.
    expect(
        "command: B's token on A's session",
        command(bearer_client(b_token), target, a_session),
        want_ok=False,
    )
    expect(
        "command: SigV4 as the backend's IAM user",
        command(sigv4_client(), target, a_session),
        want_ok=False,
    )
    expect(
        "command: A's own token on A's session (R2a F3)",
        command(bearer_client(a_token), target, a_session),
        want_ok=True,
    )
    stop = attempt(
        lambda: bearer_client(a_token).stop_runtime_session(
            agentRuntimeArn=target.harness_arn,
            qualifier=target.endpoint,
            runtimeSessionId=a_session,
        )
    )
    record("stopped_probe_session", ok=stop.ok, **stop.detail)

    # The per-user gateway refuses the member's BFF token.
    resp = httpx2.post(
        gateway_url(),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Authorization": f"Bearer {a_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        timeout=30,
    )
    record("user_gateway_with_bff_token", status=resp.status_code)

    # An API key cannot run an agent with per-user tools.
    key, _full = app.api_keys.create(
        s["workspace"],
        name="t10d",
        agent_ids=frozenset({s["agent"]}),
        lifetime=timedelta(days=1),
        actor=s["a"],
    )
    try:
        asyncio.run(
            app.runs.prepare_invoke(
                s["workspace"],
                f"apikey:{key.id}",
                s["agent"],
                build_machine_tokens(app.cfg).token,
                as_member=False,
            )
        )
        record("apikey_invoke", refused=False)
    except UserToolsNeedMemberError as exc:
        record("apikey_invoke", refused=True, error=exc.code)
    finally:
        app.api_keys.revoke(s["workspace"], key.id, actor=s["a"])


# ----------------------------------------------------------------- exchange client (#8)


def _exchange_client(app: App) -> tuple[str, str]:
    idp = boto3.client("cognito-idp", region_name=REGION)
    pool = str(app.cfg.auth_user_pool_id)
    clients = idp.list_user_pool_clients(UserPoolId=pool, MaxResults=60)["UserPoolClients"]
    cid = next(c["ClientId"] for c in clients if c["ClientName"] == "cordin-exchange")
    secret = idp.describe_user_pool_client(UserPoolId=pool, ClientId=cid)["UserPoolClient"][
        "ClientSecret"
    ]
    return str(cid), str(secret)


def _claim_names(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    claims: dict[str, Any] = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return {
        "claim_names": sorted(claims),
        "username_present": "username" in claims,
        "sub_is_client_id": claims.get("sub") == claims.get("client_id"),
    }


def _tokens(app: App, a: Session) -> dict[str, str]:
    """An exchanged token for A (what the harness sends) and a client-credentials token
    from the same client (what a shell in a runtime could mint)."""
    import httpx2

    cid, secret = _exchange_client(app)
    exchanged = boto3.client("cognito-idp", region_name=REGION).get_derived_token(
        ClientId=cid,
        ClientSecret=secret,
        SubjectToken=app.auth.fresh_access_token(a),
        SubjectTokenType="ACCESS_TOKEN",
    )["IssuedToken"]
    resp = httpx2.post(
        f"{app.cfg.auth_domain_url}/oauth2/token",
        data={"grant_type": "client_credentials", "scope": "cordin-gateway/invoke"},
        auth=(cid, secret),
        timeout=30,
    )
    resp.raise_for_status()
    return {"exchanged": str(exchanged), "client_credentials": str(resp.json()["access_token"])}


def _list_tools(token: str) -> dict[str, Any]:
    import httpx2

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
    }
    init = httpx2.post(
        gateway_url(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t10d", "version": "1"},
            },
        },
        headers=headers,
        timeout=30,
    )
    if init.status_code != 200:
        return {"initialize_status": init.status_code}
    session_id = init.headers.get("mcp-session-id")
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    resp = httpx2.post(
        gateway_url(),
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers=headers,
        timeout=30,
    )
    text = resp.text
    if "data:" in text:  # an SSE reply: take the JSON of the first data line
        text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
    try:
        body = json.loads(text)
    except ValueError:
        return {"initialize_status": 200, "status": resp.status_code}
    tools = (body.get("result") or {}).get("tools")
    names = sorted(t["name"] for t in tools) if isinstance(tools, list) else None
    out: dict[str, Any] = {
        "initialize_status": 200,
        "status": resp.status_code,
        "tools": names,
        "error": (body.get("error") or {}).get("code"),
    }
    tool = "githubv2___getAuthenticatedUser"
    if names and tool in names:
        # Through the tool filter: only the operation's declared fields may come back.
        call = httpx2.post(
            gateway_url(),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {}},
            },
            headers=headers,
            timeout=60,
        )
        text = call.text
        if "data:" in text:
            text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
        result = (json.loads(text).get("result") or {}) if text.strip() else {}
        block = next((c.get("text", "") for c in result.get("content") or []), "")
        try:
            fields = sorted(json.loads(block))
        except (ValueError, TypeError):
            fields = None
        out["call"] = {
            "status": call.status_code,
            "is_error": result.get("isError"),
            "fields": fields,
        }
    return out


def cmd_claims(args: argparse.Namespace) -> None:
    """Which claims each token carries, and what each may list on the per-user gateway.
    Run before and after the Cedar change (`--label before|after`)."""
    app = App()
    a, _b = app.members()
    tokens = _tokens(app, a)
    for kind, token in tokens.items():
        record(
            f"exchange_client_{kind}_{args.label}",
            **_claim_names(token),
            gateway=_list_tools(token),
        )


# ----------------------------------------------------------------- teardown


def cmd_teardown(_: argparse.Namespace) -> None:
    app = App()
    s = state()
    if not s:
        print("nothing recorded")
        return
    ws, actor = s["workspace"], s["a"]
    harness = app.life.harness(ws, s["agent"]) if "agent" in s else None
    if "agent" in s:
        app.publishing.delete_agent(ws, s["agent"], actor=actor, role=Role.OWNER)
    if "connector" in s:
        app.connectors.delete(ws, s["connector"], actor=actor)
    if s.get("github"):
        app.catalog.disable(ws, "github", actor=actor)
    control = boto3.client("bedrock-agentcore-control", region_name=REGION)
    names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    record(
        "teardown",
        harness_left=bool(harness and harness.harness_name in names),
        github_enabled=bool(app.catalog.entries(ws)[0].enablement),
    )
    STATE.unlink()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    sub.add_parser("probe").set_defaults(fn=cmd_probe)
    claims = sub.add_parser("claims")
    claims.add_argument("--label", choices=["before", "after"], required=True)
    claims.set_defaults(fn=cmd_claims)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
