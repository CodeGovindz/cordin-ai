"""Task 11 live test: built-in tools through the product.

One agent with `todo_write`, `retrieve_context` and Code Interpreter, published by
`PublishingService` with the AgentCore builder, then run twice with the invoker's
machine token (the API-key path, so no browser sign-in is needed):

  1. "compute 2**20 with the code interpreter": Code Interpreter must run under the
     agent's own narrow role (`aws.codeinterpreter.v1` only) and the run must be charged
     the Code Interpreter estimate;
  2. "call todo_write": a harness built-in through the hook.

Checks: the manifest names the rules and the rules item exists in AWS; the hook allowed
each call (its log); drift is empty; deleting the agent removes the harness and role
(the rules item stays by design: items are shared and never change).

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t11_product.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from _common import REPO, Recorder, session, single_instance_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.builtins import BuiltinTool, ToolRules
from cordin.domain.runtime import code_interpreter_call_micro_usd
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import (
    build_agentcore_builder,
    build_machine_tokens,
    harness_runner_factory,
    usage_limits,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.catalog import CatalogRepository
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.documents import DocumentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.events import RunError, TextDelta, ToolCall, ToolResult
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.catalog import CatalogService
from cordin.services.connectors import ConnectorService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService
from cordin.services.tools import ToolPinner

RESULTS: Final = REPO / "docs" / "research" / "task-11"
record = Recorder(RESULTS)
BUILTINS: Final = ["code_interpreter", "retrieve_context", "todo_write"]


def outputs(stack: str) -> dict[str, str]:
    s = session().client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in s["Outputs"]}


def settings(dynamodb_url: str) -> Settings:
    auth, agents, hook = (
        outputs("cordin-dev-auth"),
        outputs("cordin-dev-agents"),
        outputs("cordin-dev-tool-hook"),
    )
    return Settings(
        dynamodb_table="cordin-t11",
        dynamodb_endpoint_url=dynamodb_url,
        auth_user_pool_id=auth["UserPoolId"],
        auth_client_id=auth["BffClientId"],
        auth_domain_url=auth["AuthBaseUrl"],
        auth_invoker_client_id=auth["InvokerClientId"],
        agent_boundary_arn=agents["AgentBoundaryArn"],
        agent_role_path=agents["AgentRolePath"],
        harness_name_prefix=agents["HarnessNamePrefix"],
        publish_target="agentcore",
        tool_hook_arn=hook["ToolHookArn"],
        tool_rules_table=hook["ToolRulesTableName"],
    )


def hook_decisions(since_ms: int) -> list[dict[str, Any]]:
    logs = session().client("logs")
    found: list[dict[str, Any]] = []
    try:
        events = logs.filter_log_events(
            logGroupName="/aws/lambda/cordin-dev-tool-hook", startTime=since_ms
        ).get("events", [])
    except Exception:  # noqa: BLE001 (a missing group means no calls yet)
        return found
    for e in events:
        msg = e["message"]
        if "tool call " in msg:
            found.append({"line": msg.strip()[:200]})
    return found


def run(cfg: Settings) -> None:
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    t = cfg.dynamodb_table
    agents = AgentRepository(db, t)
    life = LifecycleRepository(db, t, clock=clock)
    workspaces = WorkspaceRepository(db, t)
    connectors = ConnectorService(
        ConnectorRepository(db, t, clock=clock),
        life,
        None,
        clock=clock,
        documents=DocumentRepository(db, t, clock=clock),
    )
    catalog = CatalogService(CatalogRepository(db, t, clock=clock), life, None)
    publishing = PublishingService(
        agents, life, workspaces, build_agentcore_builder(cfg), ToolPinner(connectors, catalog)
    )
    runs = RunService(
        agents,
        life,
        RunRepository(db, t),
        LocalStrandsRunner(bedrock_model_factory(cfg.aws_region)),
        UsageRepository(db, t),
        usage_limits(cfg),
        harness_runners=harness_runner_factory(cfg),
    )
    machine = build_machine_tokens(cfg)
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t11").id
    spec = AgentSpec.model_validate(
        {
            "name": "t11 built-ins",
            "instructions": "You test tools. Do exactly what the user asks, call each tool "
            "at most once, and reply with only the result.",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 800},
            },
            "limits": {"max_iterations": 4, "max_tokens_per_run": 20000, "timeout_seconds": 120},
            "builtin_tools": BUILTINS,
        }
    )
    agent = agents.create(ws, spec)
    publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
    started = time.monotonic()
    d = publishing.publish(ws, agent.id, 1, actor=owner)
    m = d.manifest
    rules = ToolRules.of([BuiltinTool(b) for b in BUILTINS])
    item = (
        session()
        .client("dynamodb")
        .get_item(TableName=str(cfg.tool_rules_table), Key={"pk": {"S": rules.name}})
        .get("Item")
    )
    record(
        "published",
        state=d.state.value,
        seconds=round(time.monotonic() - started, 1),
        rules_name_matches=bool(m and m.tool_rules_name == rules.name),
        rules_item_stored=bool(item and item["rules"]["S"] == rules.canonical()),
    )

    async def ask(label: str, message: str) -> None:
        since = int(time.time() * 1000) - 5000
        prepared = await runs.prepare_invoke(
            ws, f"apikey:t11-{uuid.uuid4().hex[:8]}", agent.id, machine.token, as_member=False
        )
        text, calls, previews, error = "", [], [], None
        async for event in runs.stream(prepared, message):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, ToolCall):
                calls.append(event.name)
            elif isinstance(event, ToolResult):
                calls.append(f"result:{event.status}")
                previews.append(event.preview[:120])
            elif isinstance(event, RunError):
                error = event.code
        run = RunRepository(db, t).get(ws, prepared.run.id)
        await asyncio.sleep(15)  # Lambda logs arrive with a delay
        ci_calls = calls.count("code_interpreter")
        record(
            label,
            tool_events=calls,
            previews=previews,
            reply=text.strip()[:120],
            error=error,
            cost_micro_usd=run.cost_micro_usd,
            code_interpreter_calls=ci_calls,
            ci_estimate_included=run.cost_micro_usd >= ci_calls * code_interpreter_call_micro_usd(),
            hook=hook_decisions(since),
        )

    asyncio.run(
        ask(
            "code_interpreter_run",
            "Use the code_interpreter tool once to compute 2**20 in Python and reply with "
            "only the number.",
        )
    )
    asyncio.run(ask("todo_write_run", "Call todo_write once with one item: 'check'. Reply OK."))
    record("drift", findings=[f.model_dump(mode="json") for f in publishing.drift(ws, agent.id)])

    harness = life.harness(ws, agent.id)
    publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    control = session().client("bedrock-agentcore-control")
    names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    iam = session().client("iam")
    role_left = False
    if harness is not None:
        try:
            iam.get_role(RoleName=harness.role_name)
            role_left = True
        except iam.exceptions.NoSuchEntityException:
            pass
    record(
        "after_delete",
        harness_left=bool(harness and harness.harness_name in names),
        role_left=role_left,
    )
    print(json.dumps({"done": True}))


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        run(settings(f"http://127.0.0.1:{port}"))
    finally:
        local.stop()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
