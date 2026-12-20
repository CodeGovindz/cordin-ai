"""Task 10 live test: shared-credential connectors through the shared tool gateway.

  run       create a connector for httpbin.org (with a throwaway key in a header), two
            agents that may call different operations, publish both, and check:
            the allowed agent's tool call works and carries the key; the other agent
            sees only its own operation; the backend's own identity, which has no
            Cedar policy, sees no tools; which headers reach the API (R3 F27, Baggage);
            DEFAULT works as a qualifier (testing a candidate); a version without tools
            removes the gateway; an out-of-band policy edit is reported as drift.
            Then delete the agents and the connector and check nothing is left.
  teardown  delete what an interrupted `run` left behind (recorded in
            docs/research/task-10/.state).

Uses the app's own ConnectorService, PublishingService, AgentCoreBuilder, RunService
and HarnessRunner, with DynamoDB Local for Cordin's records. Runs use the API key path
(a `cordin-invoker` machine token).
    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t10_tools.py run
"""

import argparse
import asyncio
import json
import secrets
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from _common import REPO, Recorder, session, single_instance_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # for `scripts`
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.compiler import harness_name, tool_policy_name
from cordin.domain.connectors import ApiKeyAuth, CredentialLocation
from cordin.domain.lifecycle import HarnessRecord
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import (
    build_agentcore_builder,
    build_agentcore_tools,
    build_machine_tokens,
    harness_runner_factory,
    usage_limits,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.base import UsageMeter
from cordin.runners.events import RunError, TextDelta, ToolCall, ToolResult
from cordin.runners.harness import HarnessTarget
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.connectors import ConnectorService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService

RESULTS: Final = REPO / "docs" / "research" / "task-10"
STATE: Final = RESULTS / ".state"
record = Recorder(RESULTS)
CONNECTOR_NAME: Final = "t10 httpbin"

HTTPBIN: Final = {
    "openapi": "3.0.3",
    "info": {"title": "httpbin", "version": "1"},
    "servers": [{"url": "https://httpbin.org"}],
    "paths": {
        "/headers": {
            "get": {
                "operationId": "getHeaders",
                "summary": "Returns the request's HTTP headers as JSON",
                "responses": {"200": {"description": "The headers"}},
            }
        },
        "/uuid": {
            "get": {
                "operationId": "getUuid",
                "summary": "Returns a random UUID",
                "responses": {"200": {"description": "A UUID"}},
            }
        },
    },
}


def spec(name: str, instructions: str, connector_id: str | None, ops: list[str]) -> AgentSpec:
    tools = [{"connector_id": connector_id, "operations": ops}] if connector_id else []
    return AgentSpec.model_validate(
        {
            "name": name,
            "instructions": instructions,
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 800},
            },
            "limits": {"max_iterations": 4, "max_tokens_per_run": 12000, "timeout_seconds": 90},
            "tools": tools,
        }
    )


def outputs(stack: str) -> dict[str, str]:
    s = session().client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in s["Outputs"]}


def settings(dynamodb_url: str) -> Settings:
    auth, agents, tools = (
        outputs("cordin-dev-auth"),
        outputs("cordin-dev-agents"),
        outputs("cordin-dev-tools"),
    )
    return Settings(
        dynamodb_table="cordin-t10",
        dynamodb_endpoint_url=dynamodb_url,
        auth_user_pool_id=auth["UserPoolId"],
        auth_client_id=auth["BffClientId"],
        auth_domain_url=auth["AuthBaseUrl"],
        auth_invoker_client_id=auth["InvokerClientId"],
        agent_boundary_arn=agents["AgentBoundaryArn"],
        agent_role_path=agents["AgentRolePath"],
        harness_name_prefix=agents["HarnessNamePrefix"],
        publish_target="agentcore",
        tools_gateway_arn=tools["ToolsGatewayArn"],
        tools_policy_engine_id=tools["ToolsPolicyEngineId"],
        connector_secret_prefix=tools["ConnectorSecretPrefix"],
        credential_provider_prefix=tools["CredentialProviderPrefix"],
    )


def save_state(**fields: Any) -> None:
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    state.update(fields)
    STATE.write_text(json.dumps(state), encoding="utf-8")


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        run(settings(f"http://127.0.0.1:{port}"))
    finally:
        local.stop()


def run(cfg: Settings) -> None:
    dynamodb = create_dynamodb_client(cfg)
    create_table(dynamodb, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    agents = AgentRepository(dynamodb, cfg.dynamodb_table)
    life = LifecycleRepository(dynamodb, cfg.dynamodb_table, clock=clock)
    workspaces = WorkspaceRepository(dynamodb, cfg.dynamodb_table)
    tools = build_agentcore_tools(cfg)
    builder = build_agentcore_builder(cfg, tools)
    connectors = ConnectorService(
        ConnectorRepository(dynamodb, cfg.dynamodb_table, clock=clock), life, tools, clock=clock
    )
    service = PublishingService(agents, life, workspaces, builder, connectors)
    runs = RunService(
        agents,
        life,
        RunRepository(dynamodb, cfg.dynamodb_table),
        LocalStrandsRunner(bedrock_model_factory(cfg.aws_region)),
        UsageRepository(dynamodb, cfg.dynamodb_table),
        usage_limits(cfg),
        harness_runners=harness_runner_factory(cfg),
    )
    machine = build_machine_tokens(cfg)
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t10").id
    save_state(tenant=ws, agents=[])

    # A throwaway value: httpbin echoes request headers, so the reply shows whether the
    # gateway injected it. Only a yes/no is recorded, never the value.
    marker = f"t10-{secrets.token_hex(8)}"
    started = time.monotonic()
    connector = connectors.create(
        ws,
        name=CONNECTOR_NAME,
        description="Task 10 live test",
        document=HTTPBIN,
        auth=ApiKeyAuth(CredentialLocation.HEADER, "X-Cordin-Test"),
        api_key=marker,
        actor=owner,
    )
    save_state(connector=connector.id)
    revision = connectors.revisions(ws, connector.id)[0]
    record(
        "connector_created",
        seconds=round(time.monotonic() - started, 1),
        revision=revision.number,
        status=revision.status.value,
        target=revision.target_name,
        operations=[o.operation_id for o in revision.operations],
    )

    caller = agents.create(
        ws,
        spec(
            "t10 caller",
            "You test an HTTP tool. Call the getHeaders tool exactly once, then reply with "
            "the exact JSON it returned and nothing else.",
            connector.id,
            ["getHeaders"],
        ),
    )
    other = agents.create(
        ws,
        spec(
            "t10 other",
            "Reply with the exact names of every tool you can call, comma separated, and "
            "nothing else. Do not call any tool. If you have none, reply NONE.",
            connector.id,
            ["getUuid"],
        ),
    )
    save_state(agents=[caller.id, other.id])
    for agent in (caller, other):
        life.create_version(
            agent,
            expected_revision=1,
            actor=owner,
            tools=connectors.pin(ws, agent.spec.tools),
            pin=connectors.pin_items(ws, agent.id, connectors.pin(ws, agent.spec.tools)),
        )
        started = time.monotonic()
        d = service.publish(ws, agent.id, 1, actor=owner)
        m = d.manifest
        record(
            "published",
            agent=agent.spec.name,
            state=d.state.value,
            seconds=round(time.monotonic() - started, 1),
            policy=bool(m and m.tool_policy_id),
            endpoint=m.endpoint if m else None,
        )

    async def collect(label: str, events: Any, started: float) -> str:
        text, error, calls = "", None, []
        async for event in events:
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, ToolCall):
                calls.append(event.model_dump(include={"name"}))
            elif isinstance(event, ToolResult):
                calls.append({"result": event.status})  # the preview may hold the marker
            elif isinstance(event, RunError):
                error = event.code
        record(
            label,
            seconds=round(time.monotonic() - started, 1),
            error=error,
            tool_events=calls,
            chars=len(text),
        )
        return text

    async def invoke(label: str, agent_id: str, message: str) -> str:
        started = time.monotonic()
        prepared = await runs.prepare_invoke(
            ws, "apikey:t10", agent_id, machine.token, as_member=False
        )
        return await collect(label, runs.stream(prepared, message), started)

    async def on_default(label: str, agent_id: str, message: str) -> str:
        """The live version through DEFAULT, as a candidate's test run is (Task 10)."""
        started = time.monotonic()
        deployment = life.deployment(ws, agent_id, life.pointer(ws, agent_id).live or "")
        arn = deployment.manifest.harness_arn if deployment.manifest else ""
        runner = harness_runner_factory(cfg)(HarnessTarget(str(arn), "DEFAULT"), machine.token())
        spec_ = life.version(ws, agent_id, deployment.version).spec
        return await collect(label, runner.run(spec_, message, UsageMeter()), started)

    reply = asyncio.run(invoke("caller_invoke", caller.id, "Go."))
    header_names = sorted(
        {h for h in _headers(reply)} - {"X-Cordin-Test"}
    )  # values are not recorded
    record(
        "caller_headers",
        key_injected=marker in reply,
        header_names=header_names,
        baggage_reached_api=any(h.lower() == "baggage" for h in header_names),
    )
    other_reply = asyncio.run(invoke("other_invoke", other.id, "Which tools?"))
    record(
        "other_tools", reply=other_reply.strip()[:200], sees_getHeaders="getHeaders" in other_reply
    )
    asyncio.run(on_default("caller_on_default", caller.id, "Go."))

    record("backend_identity_tools_list", **_tools_list(cfg))

    # Drift: an out-of-band edit of the other agent's policy.
    other_harness = life.harness(ws, other.id)
    findings = service.drift(ws, other.id)
    record("drift_before", findings=[f.resource for f in findings])
    if other_harness is None:
        sys.exit("no harness record for the other agent")
    [policy] = tools.policies_named(tool_policy_name(other_harness.harness_name, 1))
    original = policy["definition"]["cedar"]["statement"]
    widened = original.replace(
        '___getUuid"',
        '___getUuid",\n    AgentCore::Action::"' + revision.target_name + '___getHeaders"',
    )
    control = session().client("bedrock-agentcore-control")
    control.update_policy(
        policyEngineId=cfg.tools_policy_engine_id,
        policyId=policy["policyId"],
        definition={"cedar": {"statement": widened}},
    )
    tools._wait_policy(policy["policyId"])
    findings = service.drift(ws, other.id)
    record(
        "drift_after_edit", findings=[(f.drift_class.value, f.resource, f.actual) for f in findings]
    )
    control.update_policy(
        policyEngineId=cfg.tools_policy_engine_id,
        policyId=policy["policyId"],
        definition={"cedar": {"statement": original}},
    )
    tools._wait_policy(policy["policyId"])
    record("drift_after_restore", findings=[f.resource for f in service.drift(ws, other.id)])

    # A version without tools removes the gateway from the harness.
    agents.replace(
        ws, other.id, spec("t10 other", other.spec.instructions, None, []), expected_revision=1
    )
    life.create_version(agents.get(ws, other.id), expected_revision=2, actor=owner)
    d = service.publish(ws, other.id, 2, actor=owner)
    hv = d.manifest.harness_version if d.manifest else None
    got = control.get_harness(harnessId=other_harness.harness_id, harnessVersion=hv)["harness"]
    record(
        "no_tools_version",
        state=d.state.value,
        tools=got.get("tools"),
        allowed_tools=got.get("allowedTools"),
        policies=[p["name"] for p in tools.policies_named(other_harness.harness_name)],
    )
    asyncio.run(invoke("other_without_tools", other.id, "Which tools?"))

    # Delete everything through the application.
    harnesses = [life.harness(ws, a.id) for a in (caller, other)]
    for agent in (caller, other):
        service.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    started = time.monotonic()
    connectors.delete(ws, connector.id, actor=owner)
    record("connector_deleted", seconds=round(time.monotonic() - started, 1))
    gone(cfg, ws, connector.id, harnesses)
    STATE.unlink()


def _headers(reply: str) -> list[str]:
    try:
        start = reply.index("{")
        body = json.loads(reply[start : reply.rindex("}") + 1])
    except ValueError:
        return []
    headers = body.get("headers", body)
    return [str(k) for k in headers] if isinstance(headers, dict) else []


def _tools_list(cfg: Settings) -> dict[str, Any]:
    """MCP tools/list on the gateway, signed with the backend's own credentials."""
    url = outputs("cordin-dev-tools")["ToolsGatewayUrl"]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    request = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    found = session().get_credentials()
    if found is None:
        sys.exit("no AWS credentials")
    credentials = found.get_frozen_credentials()
    SigV4Auth(credentials, "bedrock-agentcore", cfg.aws_region).add_auth(request)
    resp = httpx2.post(url, content=body, headers=dict(request.headers), timeout=30)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"text": resp.text[:300]}
    tools = payload.get("result", {}).get("tools") if isinstance(payload, dict) else None
    return {
        "status": resp.status_code,
        "tool_count": len(tools) if isinstance(tools, list) else None,
        "error": payload.get("error") if isinstance(payload, dict) else None,
    }


def gone(cfg: Settings, ws: str, connector_id: str, harnesses: list[HarnessRecord | None]) -> None:
    control = session().client("bedrock-agentcore-control")
    gateway_id = cfg.tools_gateway_arn.rsplit("/", 1)[1] if cfg.tools_gateway_arn else ""
    targets = control.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", [])
    policies = control.list_policies(policyEngineId=cfg.tools_policy_engine_id).get("policies", [])
    names = [h.harness_name for h in harnesses if h is not None]
    provider = f"{cfg.credential_provider_prefix}{connector_id.replace('_', '-')}"
    try:
        control.get_api_key_credential_provider(name=provider)
        provider_state = "exists"
    except control.exceptions.ResourceNotFoundException:
        provider_state = "gone"
    secrets_left = (
        session()
        .client("secretsmanager")
        .list_secrets(Filters=[{"Key": "name", "Values": [f"{cfg.connector_secret_prefix}{ws}/"]}])[
            "SecretList"
        ]
    )
    harness_names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    record(
        "after_delete",
        targets_left=[
            t["name"] for t in targets if str(t.get("description", "")).startswith("t10")
        ],
        policies_left=[p["name"] for p in policies if any(p["name"].startswith(n) for n in names)],
        provider=provider_state,
        secrets_left=len(secrets_left),
        harnesses_left=[n for n in names if n in harness_names],
    )


def cmd_teardown(_: argparse.Namespace) -> None:
    if not STATE.exists():
        print("nothing recorded")
        return
    state = json.loads(STATE.read_text(encoding="utf-8"))
    cfg = settings("http://127.0.0.1:19")  # not used: teardown needs AWS only
    tools = build_agentcore_tools(cfg)
    builder = build_agentcore_builder(cfg, tools)
    control = session().client("bedrock-agentcore-control")
    harnesses: list[HarnessRecord | None] = []
    for agent_id in state.get("agents", []):
        name = harness_name(cfg.harness_name_prefix, agent_id)
        found = [
            h for h in control.list_harnesses().get("harnesses", []) if h["harnessName"] == name
        ]
        rec = HarnessRecord(
            harness_name=name,
            harness_id=found[0]["harnessId"] if found else f"{name}-0000000000",
            harness_arn=found[0]["arn"] if found else "",
            role_name=f"cordin-dev-agent-{name.removeprefix(cfg.harness_name_prefix)}",
            role_arn="",
        )
        builder.cleanup(rec, lambda: None)
        harnesses.append(rec)
    gateway_id = (cfg.tools_gateway_arn or "").rsplit("/", 1)[1]
    for t in control.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        if str(t.get("description", "")).startswith("t10"):
            tools.delete_target(t["name"])
    if "connector" in state:
        tools.delete_credential(state["tenant"], state["connector"])
    gone(cfg, state["tenant"], state.get("connector", "con_none"), harnesses)
    STATE.unlink()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("teardown", cmd_teardown)):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
