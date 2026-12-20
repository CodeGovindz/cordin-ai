"""Task 9 live test: the application's publishing against AgentCore (acceptance gate 3).

  run       publish v1, invoke; publish a bad v2, invoke; roll back and measure how long
            until v1 answers again; read back what AWS holds; delete the agent and check
            that its harness, role and log groups are gone.
  teardown  delete what an interrupted `run` left behind (the harness named in
            docs/research/task-09/.agent, its role and log groups).

Uses the app's own PublishingService, AgentCoreBuilder, RunService and HarnessRunner,
with DynamoDB Local for Cordin's own records. Invokes use the API key path (a
`cordin-invoker` machine token); the member token path was proven in Task 8.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t9_publish.py run
"""

import argparse
import asyncio
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from _common import REPO, Recorder, session, single_instance_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # for `scripts`

from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.compiler import harness_name
from cordin.domain.lifecycle import HarnessRecord
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import (
    build_agentcore_builder,
    build_machine_tokens,
    harness_runner_factory,
    usage_limits,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.events import RunError, TextDelta
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService

RESULTS: Final = REPO / "docs" / "research" / "task-09"
STATE: Final = RESULTS / ".agent"
record = Recorder(RESULTS)
GOOD: Final = "ALPHA"
BAD: Final = "BROKEN"


def spec(word: str) -> AgentSpec:
    return AgentSpec.model_validate(
        {
            "name": "t9 gate",
            "instructions": f"You are a test agent. Reply with exactly the word {word} and "
            "nothing else, whatever the user writes.",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 50},
            },
            "limits": {"max_iterations": 2, "max_tokens_per_run": 2000, "timeout_seconds": 60},
        }
    )


def outputs(stack: str) -> dict[str, str]:
    s = session().client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in s["Outputs"]}


def settings(dynamodb_url: str) -> Settings:
    auth, agents = outputs("cordin-dev-auth"), outputs("cordin-dev-agents")
    return Settings(
        dynamodb_table="cordin-t9",
        dynamodb_endpoint_url=dynamodb_url,
        auth_user_pool_id=auth["UserPoolId"],
        auth_client_id=auth["BffClientId"],
        auth_domain_url=auth["AuthBaseUrl"],
        auth_invoker_client_id=auth["InvokerClientId"],
        agent_boundary_arn=agents["AgentBoundaryArn"],
        agent_role_path=agents["AgentRolePath"],
        harness_name_prefix=agents["HarnessNamePrefix"],
        publish_target="agentcore",
    )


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
    builder = build_agentcore_builder(cfg)
    service = PublishingService(agents, life, workspaces, builder)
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
    ws = workspaces.create(owner, None, "t9").id
    agent = agents.create(ws, spec(GOOD))
    STATE.write_text(agent.id, encoding="utf-8")
    record("agent_created")

    async def invoke(label: str) -> str:
        started = time.monotonic()
        prepared = await runs.prepare_invoke(
            ws, "apikey:t9", agent.id, machine.token, as_member=False
        )
        text, error = "", None
        async for event in runs.stream(prepared, "Hello, which word?"):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, RunError):
                error = event.code
        stored = runs._runs.get(ws, prepared.run.id)
        record(
            label,
            text=text.strip()[:60],
            error=error,
            version=prepared.run.version,
            seconds=round(time.monotonic() - started, 1),
            cost_micro_usd=stored.cost_micro_usd,
        )
        return text

    def publish(label: str, number: int) -> Any:
        started = time.monotonic()
        d = service.publish(ws, agent.id, number, actor=owner)
        m = d.manifest
        record(
            label,
            state=d.state.value,
            seconds=round(time.monotonic() - started, 1),
            endpoint=m.endpoint if m else None,
            harness_version=m.harness_version if m else None,
            model_lifecycle=m.model_lifecycle if m else None,
            has_request_hash=bool(m and m.request_sha256),
        )
        return d

    life.create_version(agent, expected_revision=1, actor=owner)
    publish("publish_v1", 1)
    asyncio.run(invoke("invoke_v1"))

    agents.replace(ws, agent.id, spec(BAD), expected_revision=1)
    life.create_version(agents.get(ws, agent.id), expected_revision=2, actor=owner)
    publish("publish_v2_bad", 2)
    asyncio.run(invoke("invoke_v2_bad"))

    started = time.monotonic()
    service.rollback(ws, agent.id, actor=owner)
    flipped = round(time.monotonic() - started, 2)
    text = asyncio.run(invoke("invoke_after_rollback"))
    record(
        "gate3_recovery",
        pointer_flip_seconds=flipped,
        seconds_until_v1_answered=round(time.monotonic() - started, 1),
        v1_answered=GOOD in text,
    )

    readback(life.harness(ws, agent.id))

    started = time.monotonic()
    harness = life.harness(ws, agent.id)
    service.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    record("delete_agent", seconds=round(time.monotonic() - started, 1))
    gone(harness)
    STATE.unlink()


def readback(harness: HarnessRecord | None) -> None:
    if harness is None:
        sys.exit("no harness record")
    control, iam = session().client("bedrock-agentcore-control"), session().client("iam")
    versions = {
        v["harnessVersion"]
        for v in control.list_harness_versions(harnessId=harness.harness_id)["harnessVersions"]
    }
    allowed = {
        v: control.get_harness(harnessId=harness.harness_id, harnessVersion=v)["harness"].get(
            "allowedTools"
        )
        for v in sorted(versions)
    }
    endpoints = {
        e["endpointName"]: e.get("liveVersion")
        for e in control.list_harness_endpoints(harnessId=harness.harness_id)["endpoints"]
    }
    role = iam.get_role(RoleName=harness.role_name)["Role"]
    logs = (
        session()
        .client("logs")
        .describe_log_groups(
            logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{harness.harness_name}-"
        )["logGroups"]
    )
    record(
        "readback",
        allowed_tools_by_version=allowed,
        endpoints=endpoints,
        role_path=role["Path"],
        role_has_boundary=role.get("PermissionsBoundary", {})
        .get("PermissionsBoundaryArn", "")
        .endswith("cordin-dev-agent-boundary"),
        log_groups=len(logs),
        log_retention_days=sorted({g.get("retentionInDays") for g in logs}, key=str),
    )


def gone(harness: HarnessRecord | None) -> None:
    if harness is None:
        return
    control, iam = session().client("bedrock-agentcore-control"), session().client("iam")
    names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    try:
        iam.get_role(RoleName=harness.role_name)
        role = "exists"
    except iam.exceptions.NoSuchEntityException:
        role = "gone"
    logs = (
        session()
        .client("logs")
        .describe_log_groups(
            logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{harness.harness_name}-"
        )["logGroups"]
    )
    record(
        "after_delete",
        harness_left=harness.harness_name in names,
        role=role,
        log_groups_left=len(logs),
    )


def cmd_teardown(_: argparse.Namespace) -> None:
    if not STATE.exists():
        print("nothing recorded")
        return
    agent_id = STATE.read_text(encoding="utf-8").strip()
    cfg = settings("http://127.0.0.1:19")  # not used: teardown needs AWS only
    builder = build_agentcore_builder(cfg)
    name = harness_name(cfg.harness_name_prefix, agent_id)
    control = session().client("bedrock-agentcore-control")
    found = [h for h in control.list_harnesses().get("harnesses", []) if h["harnessName"] == name]
    record_ = HarnessRecord(
        harness_name=name,
        harness_id=found[0]["harnessId"] if found else f"{name}-0000000000",
        harness_arn=found[0]["arn"] if found else "",
        role_name=f"cordin-dev-agent-{name.removeprefix(cfg.harness_name_prefix)}",
        role_arn="",
    )
    builder.cleanup(record_, lambda: None)
    gone(record_)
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
