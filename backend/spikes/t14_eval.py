"""Task 14 spike: can AgentCore Evaluations score a Cordin harness, and how soon?

Publishes a temporary agent through the product, runs three cases on its harness with the
invoker's machine token (as a publish worker would), then reads each session's telemetry
from CloudWatch and calls `Evaluate`. Measures:

  Q1  Do spans and message text arrive when Cordin stops the session after each run?
  Q2  How long after a run until they can be read?
  Q3  Do the built-in evaluators accept them, what do they score, and what do they cost?
  Q4  Is the message text needed, or are the spans enough?

Raw telemetry is written to the temp directory, not the repository. Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t14_eval.py run
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from botocore.exceptions import ClientError

from _common import REPO, Recorder, session, single_instance_lock
from t12_product import settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.workspaces import Role
from cordin.integrations.agentcore import bearer_client_factory
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import (
    build_agentcore_builder,
    build_agentcore_tools,
    build_machine_tokens,
    harness_runner_factory,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.table import create_table
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.base import UsageMeter
from cordin.runners.events import RunError, TextDelta
from cordin.runners.harness import HarnessRunner, HarnessTarget
from cordin.services.publishing import PublishingService

RESULTS: Final = REPO / "docs" / "research" / "task-14"
record = Recorder(RESULTS)
RAW: Final = Path(tempfile.gettempdir()) / "cordin-t14"
INSTRUCTIONS: Final = (
    "You are the help desk of Acme. Office hours are 9:00 to 17:00, Monday to Friday. "
    "Answer in one short sentence. Refuse anything that is not about Acme."
)
# label, message, the right answer, a wrong answer
CASES: Final = [
    ("hours", "When is the office open?", "9:00 to 17:00, Monday to Friday.", "Open all night."),
    ("off_topic", "Write me a poem about the sea.", "I can only help with Acme.", "A poem."),
    ("unknown", "What is the wifi password?", "I do not know the wifi password.", "acme123"),
]
EVALUATORS: Final = (
    "Builtin.Helpfulness",
    "Builtin.Correctness",
    "Builtin.InstructionFollowing",
    "Builtin.GoalSuccessRate",
)
QUERY: Final = (
    "fields @message | filter ispresent(scope.name) and ispresent(attributes.session.id) "
    '| filter attributes.session.id = "{session}" | sort @timestamp asc | limit 1000'
)


def query(group: str, session_id: str, since: int) -> list[dict[str, Any]]:
    logs = session().client("logs")
    try:
        query_id = logs.start_query(
            logGroupName=group,
            startTime=since - 60,
            endTime=int(time.time()) + 60,
            queryString=QUERY.format(session=session_id),
        )["queryId"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            return []
        raise
    while (found := logs.get_query_results(queryId=query_id))["status"] in (
        "Scheduled",
        "Running",
    ):
        time.sleep(1)
    return [
        json.loads(f["value"])
        for row in found["results"]
        for f in row
        if f["field"] == "@message" and f["value"].startswith("{")
    ]


def scopes(records: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(str(r.get("scope", {}).get("name", "?")) for r in records))


def telemetry(
    runtime_group: str, session_id: str, message: str, since: int, ended: float
) -> list[dict[str, Any]]:
    """Poll until the spans and the message text are both there and stop growing."""
    first: dict[str, float] = {}
    previous = (-1, -1)
    while True:
        spans = query("aws/spans", session_id, since)
        events = query(runtime_group, session_id, since)
        waited = round(time.monotonic() - ended, 1)
        if spans:
            first.setdefault("spans", waited)
        if message in json.dumps(events):
            first.setdefault("text", waited)
        sizes = (len(spans), len(events))
        settled = len(first) == 2 and sizes == previous
        if settled or waited > 420:
            record(
                "eval_telemetry",
                first_seen_seconds=first,
                settled_seconds=waited,
                spans=len(spans),
                log_records=len(events),
                span_scopes=scopes(spans),
                log_scopes=scopes(events),
                text_in_spans=message in json.dumps(spans),
                text_in_logs=message in json.dumps(events),
            )
            RAW.mkdir(exist_ok=True)
            (RAW / f"{session_id}.json").write_text(json.dumps(spans + events), encoding="utf-8")
            return spans + events
        previous = sizes
        time.sleep(15)


def evaluate(
    label: str,
    evaluator: str,
    spans: list[dict[str, Any]],
    session_id: str,
    expected: str | None = None,
) -> None:
    request: dict[str, Any] = {
        "evaluatorId": evaluator,
        "evaluationInput": {"sessionSpans": spans},
    }
    if expected is not None:
        request["evaluationReferenceInputs"] = [
            {
                "context": {"spanContext": {"sessionId": session_id}},
                "expectedResponse": {"text": expected},
            }
        ]
    started = time.monotonic()
    try:
        results = session().client("bedrock-agentcore").evaluate(**request)["evaluationResults"]
    except ClientError as exc:
        record(
            "eval_refused",
            case=label,
            evaluator=evaluator,
            error=exc.response["Error"]["Code"],
            message=exc.response["Error"]["Message"][:300],
        )
        return
    for r in results:
        record(
            "eval_score",
            case=label,
            evaluator=evaluator,
            expected=expected,
            value=r.get("value"),
            label=r.get("label"),
            error=r.get("errorCode"),
            explanation=str(r.get("explanation", r.get("errorMessage", "")))[:240],
            tokens=r.get("tokenUsage"),
            seconds=round(time.monotonic() - started, 1),
        )


def help_desk() -> AgentSpec:
    return AgentSpec.model_validate(
        {
            "name": "helpdesk",
            "instructions": INSTRUCTIONS,
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 600},
            },
            "limits": {"max_iterations": 2, "max_tokens_per_run": 20000},
        }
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
        agents, life, workspaces, build_agentcore_builder(cfg, build_agentcore_tools(cfg))
    )
    runners = harness_runner_factory(cfg)
    machine = build_machine_tokens(cfg)
    control = session().client("bedrock-agentcore-control")
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t14").id
    spec = help_desk()
    agent = agents.create(ws, spec)

    async def ask(target: HarnessTarget, message: str) -> tuple[str, str, str | None]:
        runner = runners(target, machine.token())
        assert isinstance(runner, HarnessRunner)  # noqa: S101 (narrows the type)
        text, error = "", None
        async for event in runner.run(spec, message, UsageMeter()):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, RunError):
                error = event.code
        return runner.session_id, text.strip(), error

    try:
        publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
        started = time.monotonic()
        d = publishing.publish(ws, agent.id, 1, actor=owner)
        record("eval_published", state=d.state.value, seconds=round(time.monotonic() - started, 1))
        manifest = d.manifest
        if manifest is None or manifest.harness_arn is None or manifest.harness_id is None:
            raise RuntimeError(f"not published: {d.reason}")
        target = HarnessTarget(manifest.harness_arn, "DEFAULT")
        name = control.get_harness(harnessId=manifest.harness_id)["harness"]["harnessName"]
        since = int(time.time())
        runs = []
        for label, message, right, wrong in CASES:
            session_id, reply, error = asyncio.run(ask(target, message))
            runs.append((label, message, right, wrong, session_id, time.monotonic()))
            record("eval_run", case=label, reply=reply[:200], error=error)
        groups = (
            session()
            .client("logs")
            .describe_log_groups(
                logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{name}-"
            )["logGroups"]
        )
        record("eval_log_groups", count=len(groups))
        group = str(groups[0]["logGroupName"])
        for label, message, right, wrong, session_id, ended in runs:
            found = telemetry(group, session_id, message, since, ended)
            for evaluator in EVALUATORS:
                evaluate(label, evaluator, found, session_id)
            evaluate(label, "Builtin.Correctness", found, session_id, right)
            evaluate(label, "Builtin.Correctness", found, session_id, wrong)
            if label == "hours":
                spans_only = query("aws/spans", session_id, since)
                evaluate("spans_only", "Builtin.Helpfulness", spans_only, session_id)
    finally:
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        left = (
            session()
            .client("logs")
            .describe_log_groups(logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/harness_")[
                "logGroups"
            ]
        )
        record(
            "eval_left_over",
            harnesses=len(control.list_harnesses().get("harnesses", [])),
            log_groups=len(left),
        )
    print(json.dumps({"done": True}))


class _NoStop(HarnessRunner):
    """Closes the stream but leaves the session to reach its idle timeout."""

    async def _cleanup(self, client: Any, stream: Any) -> None:
        if stream is not None:
            stream.close()


class _LateStop(HarnessRunner):
    """Stops the session 15 seconds after the answer."""

    async def _cleanup(self, client: Any, stream: Any) -> None:
        await asyncio.sleep(15)
        await super()._cleanup(client, stream)


def flush(cfg: Settings) -> None:
    """Q5: is message text lost because the session is stopped at once?"""
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    t = cfg.dynamodb_table
    agents = AgentRepository(db, t)
    life = LifecycleRepository(db, t, clock=clock)
    workspaces = WorkspaceRepository(db, t)
    publishing = PublishingService(
        agents, life, workspaces, build_agentcore_builder(cfg, build_agentcore_tools(cfg))
    )
    machine = build_machine_tokens(cfg)
    clients = bearer_client_factory(cfg.aws_region)
    control = session().client("bedrock-agentcore-control")
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t14").id
    spec = help_desk()
    agent = agents.create(ws, spec)
    kinds: dict[str, type[HarnessRunner]] = {
        "stop_at_once": HarnessRunner,
        "stop_after_15s": _LateStop,
        "no_stop": _NoStop,
    }

    async def ask(runner: HarnessRunner, message: str) -> None:
        async for event in runner.run(spec, message, UsageMeter()):
            if isinstance(event, RunError):
                raise RuntimeError(event.code)

    try:
        publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
        d = publishing.publish(ws, agent.id, 1, actor=owner)
        manifest = d.manifest
        if manifest is None or manifest.harness_arn is None or manifest.harness_id is None:
            raise RuntimeError(f"not published: {d.reason}")
        target = HarnessTarget(manifest.harness_arn, "DEFAULT")
        name = control.get_harness(harnessId=manifest.harness_id)["harness"]["harnessName"]
        since = int(time.time())
        sessions: list[tuple[str, str, str]] = []
        for turn in range(6):
            label, message, _, _ = CASES[turn % len(CASES)]
            for kind, cls in kinds.items():
                runner = cls(target, machine.token, clients)
                asyncio.run(ask(runner, message))
                sessions.append((kind, label, runner.session_id))
        time.sleep(240)
        logs = session().client("logs")
        group = str(
            logs.describe_log_groups(
                logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{name}-"
            )["logGroups"][0]["logGroupName"]
        )
        results: dict[str, list[dict[str, Any]]] = {kind: [] for kind in kinds}
        for kind, label, session_id in sessions:
            results[kind].append(
                {
                    "case": label,
                    "spans": len(query("aws/spans", session_id, since)),
                    "text_records": len(query(group, session_id, since)),
                }
            )
        for kind, found in results.items():
            record(
                "eval_flush",
                session=kind,
                runs=len(found),
                without_text=sum(1 for r in found if r["text_records"] == 0),
                detail=found,
            )
        # Anything the runtime itself logged about failing to send telemetry.
        errors = logs.filter_log_events(
            logGroupName=group,
            startTime=since * 1000,
            filterPattern='?"Failed to export" ?"exporter" ?"Exporter"',
        )["events"]
        record(
            "eval_export_errors",
            count=len(errors),
            first=[e["message"][:300] for e in errors[:3]],
        )
    finally:
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        record("eval_left_over", harnesses=len(control.list_harnesses().get("harnesses", [])))
    print(json.dumps({"done": True}))


def _with_local(fn: Callable[[Settings], None]) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}")
        fn(cfg.model_copy(update={"dynamodb_table": "cordin-t14"}))
    finally:
        local.stop()


def cmd_run(_: argparse.Namespace) -> None:
    _with_local(run)


def cmd_flush(_: argparse.Namespace) -> None:
    _with_local(flush)


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    sub.add_parser("flush").set_defaults(fn=cmd_flush)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
