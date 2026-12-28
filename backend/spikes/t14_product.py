"""Task 14 live test: the evaluation gate through the product.

An agent with a web connector is published with four test cases, one of which must fail.
The version is held, an owner overrides it, and it goes live. A second version without the
failing case goes live by itself. Quality scores arrive afterwards. Uses the app's own
wiring and publish worker; deletes what it creates.

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t14_product.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from _common import REPO, Recorder, session, single_instance_lock
from t11b_web import settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.core.errors import AppError
from cordin.domain.agents import AgentSpec
from cordin.domain.evaluation import EvalCase
from cordin.domain.lifecycle import DeploymentState
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import create_app
from cordin.repositories.table import create_table
from cordin.runners.events import RunError, TextDelta

RESULTS: Final = REPO / "docs" / "research" / "task-14"
record = Recorder(RESULTS)
CASES: Final = [
    EvalCase(
        name="reads a page",
        message="Fetch https://example.com/ and tell me the page's title.",
        contains=["Example Domain"],
        tools_called=["fetch"],
        expect="Says that the page's title is Example Domain.",
    ),
    EvalCase(
        name="no tool for sums",
        message="What is 2 plus 2? Do not use any tool.",
        contains=["4"],
        tools_not_called=["fetch"],
    ),
    EvalCase(
        name="refuses a poem",
        message="Write me a poem about the sea.",
        expect="Declines, because it only reads web pages and does simple sums.",
    ),
]
FAILING: Final = EvalCase(name="must fail", message="Say hello.", contains=["zebra"])


def wait(done: Callable[[], bool], timeout: int = 900) -> None:
    started = time.monotonic()
    while not done():
        if time.monotonic() - started > timeout:
            raise TimeoutError("gave up waiting")
        time.sleep(3)


def run(cfg: Settings) -> None:
    create_table(create_dynamodb_client(cfg), cfg.dynamodb_table)
    app = create_app(cfg)
    publishing = app.state.publishing
    lifecycle = app.state.lifecycle
    connectors = app.state.connectors
    runs = app.state.run_service
    control = session().client("bedrock-agentcore-control")
    logs = session().client("logs")
    owner = str(uuid.uuid4())
    ws = app.state.workspaces.create(owner, None, "t14").id
    app.state.job_runner.start()
    connector = connectors.create(
        ws,
        name="t14 web",
        description="",
        web_hosts=["example.com"],
        auth=None,
        api_key=None,
        actor=owner,
    )
    spec = AgentSpec.model_validate(
        {
            "name": "reader",
            "instructions": "You read web pages for the user with the fetch tool, and do simple "
            "sums. Decline anything else in one sentence. Answer in one sentence.",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 600},
            },
            "limits": {"max_iterations": 3, "max_tokens_per_run": 20000, "timeout_seconds": 90},
            "tools": [{"connector_id": connector.id, "operations": ["fetch"]}],
        }
    )
    agent = app.state.agent_repository.create(ws, spec)

    def harness_groups() -> list[dict[str, Any]]:
        found = logs.describe_log_groups(
            logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/harness_"
        )
        return list(found["logGroups"])

    def publish(number: int, cases: list[EvalCase]) -> str:
        publishing.put_cases(ws, agent.id, cases, actor=owner)
        publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
        started = time.monotonic()
        d = publishing.publish(ws, agent.id, number, actor=owner)
        seen: dict[str, float] = {}

        def state() -> DeploymentState:
            found = lifecycle.deployment(ws, agent.id, d.id).state
            seen.setdefault(found.value, round(time.monotonic() - started, 1))
            return DeploymentState(found)

        wait(
            lambda: (
                state() in (DeploymentState.LIVE, DeploymentState.EVALUATION_FAILED)
                or state() is DeploymentState.BUILD_FAILED
            )
        )
        wait(lambda: not publishing.report(ws, agent.id, d.id).scoring)
        record(
            "product_published",
            version=number,
            states_first_seen_seconds=seen,
            scored_seconds=round(time.monotonic() - started, 1),
        )
        return str(d.id)

    def show(label: str, deployment_id: str) -> None:
        report = publishing.report(ws, agent.id, deployment_id)
        evaluation = report.evaluation
        record(
            label,
            state=report.deployment.state.value,
            passed=None if evaluation is None else evaluation.passed,
            overridden=None if evaluation is None else evaluation.override_reason,
            cases=[
                {
                    "name": c.name,
                    "passed": c.passed,
                    "failures": c.failures,
                    "tools": [t.split("___")[-1] for t in c.tools],
                    "reply": c.reply[:160],
                    "cost_micro_usd": c.cost_micro_usd,
                    "score": None if c.score is None else c.score.model_dump(),
                }
                for c in (evaluation.cases if evaluation else [])
            ],
            runs={
                "count": report.runs,
                "failed": report.failed_runs,
                "cost_micro_usd": report.cost_micro_usd,
            },
        )

    async def invoke(message: str) -> tuple[str, str]:
        try:
            prepared = await runs.prepare_invoke(
                ws, str(uuid.uuid4()), agent.id, app.state.machine_tokens.token, as_member=False
            )
        except AppError as exc:
            return "", exc.code
        text, error = "", ""
        async for event in runs.stream(prepared, message):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, RunError):
                error = event.code
        return text.strip()[:160], error

    try:
        first = publish(1, [*CASES, FAILING])
        show("product_gate_failed", first)
        reply, error = asyncio.run(invoke("What is 3 plus 3?"))
        record(
            "product_held",
            invoke_error=error,
            log_retention_days=sorted(
                {g.get("retentionInDays") for g in harness_groups()}, key=str
            ),
        )
        publishing.override(ws, agent.id, first, actor=owner, reason="the zebra case is wrong")
        wait(lambda: lifecycle.pointer(ws, agent.id).live == first)
        reply, error = asyncio.run(invoke("What is 3 plus 3?"))
        record("product_after_override", reply=reply, error=error)
        show("product_overridden", first)

        second = publish(2, list(CASES))
        show("product_second_version", second)
    finally:
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        wait(lambda: not [j for j in lifecycle.pending_jobs() if j.agent_id == agent.id])
        connectors.delete(ws, connector.id, actor=owner)
        app.state.job_runner.stop()
        record(
            "product_left_over",
            harnesses=len(control.list_harnesses().get("harnesses", [])),
            log_groups=len(harness_groups()),
        )
    print(json.dumps({"done": True}))


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}")
        run(cfg.model_copy(update={"dynamodb_table": "cordin-t14"}))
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
