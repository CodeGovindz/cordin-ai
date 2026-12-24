"""Task 10b live test: per-user GitHub through the Consent Portal, and acceptance gate 5.

Cognito's sign-in pages cannot be scripted, so the two members sign in in a browser
against the locally running backend (sign-in only). This script then works with their
server-side sessions in DynamoDB Local, through the application's own services:

  setup       member A's workspace: invite B (builder), turn GitHub on, create an agent
              that may call getAuthenticatedUser, publish it (about 8 minutes).
  ask A|B     invoke the agent as A or B, with that member's own (refreshed) token.
              If consent is needed, the Consent Portal's URL is printed (Task 10c2 F58:
              run links cannot complete). The results file records only whether consent
              was asked for, and whether a GitHub login came back.
  apikey      invoke with a workspace API key: must be refused (409).
  reconnect A|B  Task 10c2: record the member's reconnect request (what the endpoint does).
  forged      Task 10c2: a tools/call with an unsigned token naming A; must be refused
              and leave A's reconnect request in place.
  teardown    delete the agent and turn GitHub off.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/auth_env.py --agentcore | Invoke-Expression
    $env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
    uv run python spikes/t10b_consent.py setup
"""

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import boto3

from _common import REPO, Recorder, single_instance_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.integrations.reconnect import create_reconnect_requests
from cordin.main import (
    build_agentcore_builder,
    build_agentcore_tools,
    build_agentcore_user_tools,
    build_auth_service,
    build_machine_tokens,
    harness_runner_factory,
    usage_limits,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.api_keys import ApiKeyRepository
from cordin.repositories.catalog import CatalogRepository
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.sessions import Session, SessionRepository
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.events import ConsentRequired, RunError, TextDelta, ToolCall, ToolResult
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.catalog import CatalogService
from cordin.services.connectors import ConnectorService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService, UserToolsNeedMemberError
from cordin.services.tools import ToolPinner

RESULTS: Final = REPO / "docs" / "research" / "task-10b"
STATE: Final = RESULTS / ".state"
record = Recorder(RESULTS)

SPEC: Final = {
    "name": "t10b github",
    "instructions": (
        "You help members with their own GitHub account. When asked who they are on "
        "GitHub, call getAuthenticatedUser once and reply with only the `login` field. "
        "If the tool says the account must be connected first, reply exactly: CONNECT."
    ),
    "model": {
        "provider": "bedrock",
        "model_id": "us.amazon.nova-2-lite-v1:0",
        "inference": {"max_tokens": 400},
    },
    "limits": {"max_iterations": 3, "max_tokens_per_run": 8000, "timeout_seconds": 90},
    "tools": [{"catalog": "github", "operations": ["getAuthenticatedUser"]}],
}


def clock() -> datetime:
    return datetime.now(UTC)


class App:
    """The services the backend wires in main.py, against DynamoDB Local."""

    def __init__(self) -> None:
        cfg = Settings()
        if not (cfg.dynamodb_endpoint_url and cfg.user_tools_enabled and cfg.auth_enabled):
            sys.exit("run auth_env.py --agentcore and set CORDIN_DYNAMODB_ENDPOINT_URL first")
        self.cfg = cfg
        db = create_dynamodb_client(cfg)
        t = cfg.dynamodb_table
        self.db = db
        self.sessions = SessionRepository(db, t)
        self.workspaces = WorkspaceRepository(db, t)
        self.agents = AgentRepository(db, t)
        self.life = LifecycleRepository(db, t, clock=clock)
        self.auth = build_auth_service(cfg, self.sessions, self.workspaces)
        tools = build_agentcore_tools(cfg) if cfg.tools_enabled else None
        user_tools = build_agentcore_user_tools(cfg)
        connectors = ConnectorService(
            ConnectorRepository(db, t, clock=clock), self.life, tools, clock=clock
        )
        self.connectors = connectors  # Task 10d's probe adds a shared connector
        self.catalog = CatalogService(CatalogRepository(db, t, clock=clock), self.life, user_tools)
        self.publishing = PublishingService(
            self.agents,
            self.life,
            self.workspaces,
            build_agentcore_builder(cfg, tools, user_tools),
            ToolPinner(connectors, self.catalog),
        )
        self.runs = RunService(
            self.agents,
            self.life,
            RunRepository(db, t),
            LocalStrandsRunner(bedrock_model_factory(cfg.aws_region)),
            UsageRepository(db, t),
            usage_limits(cfg),
            harness_runners=harness_runner_factory(cfg),
        )
        self.api_keys = ApiKeyRepository(db, t, clock=clock)

    def members(self) -> tuple[Session, Session | None]:
        """A signed in first, B second (local dev table only; the product never scans)."""
        items = self.db.scan(
            TableName=self.cfg.dynamodb_table,
            FilterExpression="SK = :s",
            ExpressionAttributeValues={":s": {"S": "SESSION"}},
        )["Items"]
        firsts: dict[str, dict[str, Any]] = {}
        for item in sorted(items, key=lambda i: i["created_at"]["S"]):
            firsts.setdefault(item["user_sub"]["S"], item)
        if len(firsts) not in (1, 2):
            sys.exit(f"expected one or two signed-in members, found {len(firsts)}")
        found = []
        for item in firsts.values():
            session = self.sessions.get(item["PK"]["S"].removeprefix("SESSION#"))
            if session is None:
                sys.exit("a session ended; sign in again")
            found.append(session)
        return found[0], found[1] if len(found) > 1 else None


def state() -> dict[str, Any]:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save(**fields: Any) -> None:
    STATE.write_text(json.dumps({**state(), **fields}), encoding="utf-8")


def cmd_setup(_: argparse.Namespace) -> None:
    app = App()
    a, b = app.members()
    ws = a.tenant_id
    if b is not None and (b.email is None or not b.email_verified):
        sys.exit("member B needs a verified email to accept the invite")
    if b is not None and b.email and app.workspaces.membership(ws, b.user_sub) is None:
        invite = app.workspaces.create_invite(ws, b.email, Role.BUILDER, a.user_sub)
        app.workspaces.accept_invite(ws, invite.id, b.user_sub, b.email)
    entry = app.catalog.enable(ws, "github", actor=a.user_sub)
    record("github_enabled", available=entry.available, enabled=entry.enablement is not None)
    agent = app.agents.create(ws, AgentSpec.model_validate(SPEC))
    save(workspace=ws, agent=agent.id, a=a.user_sub, b=b.user_sub if b else None)
    version = app.publishing.create_version(ws, agent.id, expected_revision=1, actor=a.user_sub)
    record(
        "version",
        tools=[
            t.model_dump(include={"gateway", "target_name", "operations"}) for t in version.tools
        ],
    )
    started = time.monotonic()
    d = app.publishing.publish(ws, agent.id, 1, actor=a.user_sub)
    m = d.manifest
    record(
        "published",
        state=d.state.value,
        seconds=round(time.monotonic() - started, 1),
        user_gateway=bool(m and m.user_gateway_arn),
        tool_policy=bool(m and m.tool_policy_id),
    )
    print(f"\nConsent Portal: {app.cfg.consent_portal_url}")


_LOGIN_FIELD: Final = re.compile(r'"login"\s*:\s*"([A-Za-z0-9-]{1,39})"')


async def ask(app: App, session: Session, who: str) -> None:
    s = state()
    started = time.monotonic()
    prepared = await app.runs.prepare_invoke(
        s["workspace"],
        session.user_sub,
        s["agent"],
        lambda: app.auth.fresh_access_token(session),
        as_member=True,
    )
    text, error, calls, consent = "", None, [], []
    login: str | None = None  # from GitHub's reply itself, not the model's wording
    fields: list[str] | None = None  # what the tool filter let through (Task 10c)
    error_preview: str | None = None  # a failed call's message (Task 10c revocation check)
    async for event in app.runs.stream(prepared, "Who am I on GitHub?"):
        if isinstance(event, TextDelta):
            text += event.text
        elif isinstance(event, ToolCall):
            calls.append(event.name)
        elif isinstance(event, ToolResult):
            calls.append(f"result:{event.status}")
            if event.status == "error":
                error_preview = event.preview[:300]
            try:
                parsed = json.loads(event.preview)
                fields = sorted(parsed) if isinstance(parsed, dict) else None
            except ValueError:
                pass
            found = _LOGIN_FIELD.search(event.preview)
            if found:
                login = found.group(1)
        elif isinstance(event, ConsentRequired):
            consent.append(event)
        elif isinstance(event, RunError):
            error = event.code
    reply = text.strip()
    record(
        f"ask_{who}",
        seconds=round(time.monotonic() - started, 1),
        error=error,
        tool_events=calls,
        consent_required=[c.connector for c in consent],
        github_returned_a_login=login is not None,
        profile_fields=fields,
        model_named_it=login is not None and login in reply,
        model_said_connect=reply == "CONNECT",
        error_preview=error_preview,
    )
    if login is not None:
        print(f"\nGitHub answered for {who} as: {login}\nThe agent replied: {reply[:200]}")
    for c in consent:
        print(f"\n{c.connector} needs connecting for {who}. Open the portal and choose Connect:")
        print(f"{c.url}\n")


def cmd_ask(args: argparse.Namespace) -> None:
    app = App()
    a, b = app.members()
    who = a if args.who == "A" else b
    if who is None:
        sys.exit("member B has not signed in")
    asyncio.run(ask(app, who, args.who))


def cmd_apikey(_: argparse.Namespace) -> None:
    from datetime import timedelta

    app = App()
    s = state()
    key, _full = app.api_keys.create(
        s["workspace"],
        name="t10b",
        agent_ids=frozenset({s["agent"]}),
        lifetime=timedelta(days=1),
        actor=s["a"],
    )
    machine = build_machine_tokens(app.cfg)
    try:
        asyncio.run(
            app.runs.prepare_invoke(
                s["workspace"], f"apikey:{key.id}", s["agent"], machine.token, as_member=False
            )
        )
        record("apikey_invoke", refused=False)
    except UserToolsNeedMemberError as exc:
        record("apikey_invoke", refused=True, error=exc.code)
    app.api_keys.revoke(s["workspace"], key.id, actor=s["a"])


def cmd_direct(_: argparse.Namespace) -> None:
    """Call the per-user gateway directly with the access token the backend holds for
    member A (BFF client). The gateway must refuse it: only exchanged tokens reach tools
    (ADR-0003 decision 5, R2b F14). The token is never printed."""
    import httpx2

    app = App()
    a = app.members()[0]
    cfn = boto3.client("cloudformation", region_name="us-east-1")
    stack = cfn.describe_stacks(StackName="cordin-dev-user-tools")["Stacks"][0]
    url = next(
        o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "UserToolsGatewayUrl"
    )
    token = app.auth.fresh_access_token(a)
    resp = httpx2.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        timeout=30,
    )
    record(
        "direct_with_member_bff_token",
        status=resp.status_code,
        refused=resp.status_code in (401, 403),
    )


def _reconnect_table(app: App) -> str:
    table = app.cfg.reconnect_table
    if not table:
        sys.exit("CORDIN_RECONNECT_TABLE is not set: run auth_env.py --agentcore again")
    return table


def _flag(table: str, sub: str) -> bool:
    item = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName=table, Key={"pk": {"S": f"{sub}#github"}}, ConsistentRead=True
    )
    return "Item" in item


def cmd_reconnect(args: argparse.Namespace) -> None:
    """Task 10c2: what POST /v1/me/connections/github/reconnect does for the member."""
    app = App()
    a, b = app.members()
    who = a if args.who == "A" else b
    if who is None:
        sys.exit("member B has not signed in")
    table = _reconnect_table(app)
    expires = create_reconnect_requests(table, "us-east-1", clock).request(who.user_sub, "github")
    record(
        f"reconnect_{args.who}",
        requested=True,
        flag_present=_flag(table, who.user_sub),
        expires_in_s=round((expires - clock()).total_seconds()),
    )


def cmd_forged(_: argparse.Namespace) -> None:
    """Task 10c2: a tools/call with an unsigned token naming member A. The gateway must
    refuse it before the interceptor runs, so A's reconnect flag must survive."""
    import base64

    import httpx2

    app = App()
    a = app.members()[0]
    table = _reconnect_table(app)
    before = _flag(table, a.user_sub)

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    forged = f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part({'sub': a.user_sub})}.Zm9yZ2Vk"
    cfn = boto3.client("cloudformation", region_name="us-east-1")
    stack = cfn.describe_stacks(StackName="cordin-dev-user-tools")["Stacks"][0]
    url = next(
        o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "UserToolsGatewayUrl"
    )
    resp = httpx2.post(
        url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "githubv2___getAuthenticatedUser", "arguments": {}},
        },
        headers={
            "Authorization": f"Bearer {forged}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        timeout=30,
    )
    record(
        "forged_token_call",
        status=resp.status_code,
        refused=resp.status_code in (401, 403),
        flag_before=before,
        flag_after=_flag(table, a.user_sub),
    )


def cmd_teardown(_: argparse.Namespace) -> None:
    app = App()
    s = state()
    if not s:
        print("nothing recorded")
        return
    harness = app.life.harness(s["workspace"], s["agent"])
    app.publishing.delete_agent(s["workspace"], s["agent"], actor=s["a"], role=Role.OWNER)
    app.catalog.disable(s["workspace"], "github", actor=s["a"])
    control = boto3.client("bedrock-agentcore-control", region_name="us-east-1")
    names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    record(
        "teardown",
        harness_left=bool(harness and harness.harness_name in names),
        github_enabled=bool(app.catalog.entries(s["workspace"])[0].enablement),
    )
    STATE.unlink()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    asker = sub.add_parser("ask")
    asker.add_argument("who", choices=["A", "B"])
    asker.set_defaults(fn=cmd_ask)
    sub.add_parser("apikey").set_defaults(fn=cmd_apikey)
    sub.add_parser("direct").set_defaults(fn=cmd_direct)
    rec = sub.add_parser("reconnect")
    rec.add_argument("who", choices=["A", "B"])
    rec.set_defaults(fn=cmd_reconnect)
    sub.add_parser("forged").set_defaults(fn=cmd_forged)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
