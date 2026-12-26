"""Publish-time change (ADR-0009 amendment): one harness per deployment, live test.

One agent is published by `PublishingService` with the AgentCore builder and run with the
invoker's machine token (no browser sign-in):

  v1 published (time to live); v2 built with approval required, tried as a candidate while
  v1 keeps serving, then approved (time to live); rollback; v3 published, so v2's harness
  is deleted; an UpdateHarness from outside Cordin on the live harness (drift); log
  retention; deletion (harnesses and role gone).

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t9b_publish.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from botocore.exceptions import ClientError

from _common import REPO, Recorder, session, single_instance_lock, wait_for
from t11_product import outputs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.compiler import harness_family, harness_name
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
record = Recorder(RESULTS)


def spec(number: int) -> AgentSpec:
    return AgentSpec.model_validate(
        {
            "name": "publish time",
            "instructions": f"Reply with exactly: VERSION-{number}",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 50},
            },
            "limits": {"max_iterations": 1, "max_tokens_per_run": 4000, "timeout_seconds": 90},
        }
    )


def settings(dynamodb_url: str) -> Settings:
    auth, agents = outputs("cordin-dev-auth"), outputs("cordin-dev-agents")
    return Settings(
        dynamodb_table="cordin-t9b",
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


def run(cfg: Settings) -> None:
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    t = cfg.dynamodb_table
    agents = AgentRepository(db, t)
    life = LifecycleRepository(db, t, clock=clock)
    workspaces = WorkspaceRepository(db, t)
    publishing = PublishingService(
        agents,
        life,
        workspaces,
        build_agentcore_builder(cfg),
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
    control = session().client("bedrock-agentcore-control")
    owner, approver = str(uuid.uuid4()), str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t9b").id
    invite = workspaces.create_invite(ws, "approver@example.com", Role.OWNER, owner)
    workspaces.accept_invite(ws, invite.id, approver, "approver@example.com")
    agent = agents.create(ws, spec(1))
    family = harness_family(harness_name(cfg.harness_name_prefix, agent.id))

    def harnesses() -> dict[str, str]:
        found = control.list_harnesses().get("harnesses", [])
        return {h["harnessName"]: h["status"] for h in found if h["harnessName"].startswith(family)}

    def version(number: int) -> None:
        current = agents.get(ws, agent.id)
        if number > 1:
            current = agents.replace(ws, agent.id, spec(number), expected_revision=current.revision)
        publishing.create_version(ws, agent.id, expected_revision=current.revision, actor=owner)

    def publish(number: int) -> str:
        started = time.monotonic()
        d = publishing.publish(ws, agent.id, number, actor=owner)
        record(
            "t9b_published",
            version=number,
            state=d.state.value,
            seconds=round(time.monotonic() - started, 1),
            reason=d.reason,
            harnesses=harnesses(),
        )
        if d.state.value not in ("live", "awaiting_approval"):
            raise RuntimeError(f"v{number} is {d.state.value}: {d.reason}")
        return d.id

    async def ask(label: str, candidate: str | None = None) -> None:
        who = f"apikey:t9b-{uuid.uuid4().hex[:8]}"
        started = time.monotonic()
        if candidate is None:
            prepared = await runs.prepare_invoke(ws, who, agent.id, machine.token, as_member=False)
        else:
            prepared = await runs.prepare_deployment_test(
                ws, who, agent.id, candidate, machine.token
            )
        text, error = "", None
        stream = runs.stream(prepared, "Which version?")
        async for event in stream:
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, RunError):
                error = event.code
        record(
            label,
            reply=text.strip()[:40],
            error=error,
            seconds=round(time.monotonic() - started, 1),
        )

    def drift(label: str) -> None:
        findings = publishing.drift(ws, agent.id)
        record(
            label,
            findings=[{**f.model_dump(mode="json"), "blocking": f.blocking} for f in findings],
        )

    version(1)
    publish(1)
    asyncio.run(ask("t9b_live_v1"))

    workspaces.set_require_approval(ws, True, actor=owner)
    version(2)
    candidate = publish(2)
    asyncio.run(ask("t9b_candidate_v2", candidate))
    asyncio.run(ask("t9b_live_while_v2_waits"))
    started = time.monotonic()
    approved = publishing.approve(ws, agent.id, candidate, actor=approver)
    record(
        "t9b_approved",
        state=approved.state.value,
        seconds=round(time.monotonic() - started, 1),
    )
    asyncio.run(ask("t9b_live_v2"))
    drift("t9b_drift_clean")

    started = time.monotonic()
    publishing.rollback(ws, agent.id, actor=owner)
    record("t9b_rolled_back", seconds=round(time.monotonic() - started, 2))
    asyncio.run(ask("t9b_after_rollback"))

    workspaces.set_require_approval(ws, False, actor=owner)
    version(3)
    publish(3)  # v1 was live after the rollback, so v2's harness is now retired
    asyncio.run(ask("t9b_live_v3"))
    record("t9b_harnesses_after_v3", harnesses=harnesses())

    # Someone else updates the live harness: DEFAULT moves, and the drift check says so.
    live_id = life.pointer(ws, agent.id).live
    live = life.deployment(ws, agent.id, str(live_id)).manifest
    if live is None or live.harness_id is None:
        raise RuntimeError("nothing is live")
    try:
        control.update_harness(harnessId=live.harness_id, maxIterations=2)
    except ClientError as exc:  # cordin-<stage>-backend-denies forbids it to this identity
        if exc.response["Error"]["Code"] != "AccessDeniedException":
            raise
        record("t9b_outside_update_denied")
    else:
        wait_for(lambda: control.get_harness(harnessId=live.harness_id)["harness"], "update")
        drift("t9b_drift_after_outside_update")

    groups = (
        session()
        .client("logs")
        .describe_log_groups(
            logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{family}"
        )["logGroups"]
    )
    record(
        "t9b_log_groups",
        retention=[g.get("retentionInDays") for g in groups],
    )

    resources = life.harness(ws, agent.id)
    started = time.monotonic()
    publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    roles = session().client("iam").list_roles(PathPrefix=str(cfg.agent_role_path))["Roles"]
    record(
        "t9b_deleted",
        seconds=round(time.monotonic() - started, 1),
        harnesses_left=harnesses(),
        role_left=bool(resources and resources.role_name in [r["RoleName"] for r in roles]),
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
