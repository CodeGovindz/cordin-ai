"""Task 13 live test: the largest history Cordin sends, on a published harness.

A conversation is filled with 21 exchanges of 2 KB in an in-memory DynamoDB Local, then one
message is sent. The newest 20 (40 KB, the limit) must arrive, so the agent knows a value
from the oldest of them and not one from the exchange before it. Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t13_history.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from _common import REPO, Recorder, session, single_instance_lock
from t12_product import settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import MAX_HISTORY_BYTES, Exchange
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
from cordin.repositories.conversations import ConversationRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.events import RunError, TextDelta, Usage
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService

RESULTS: Final = REPO / "docs" / "research" / "task-13"
record = Recorder(RESULTS)
EXCHANGE_BYTES: Final = MAX_HISTORY_BYTES // 20
REPLY: Final = "Noted."
FILLER: Final = "The team reviewed the weekly delivery plan and agreed on the next steps. "


def exchange(fact: str) -> Exchange:
    """A message carrying `fact`, padded so that the exchange is exactly EXCHANGE_BYTES."""
    size = EXCHANGE_BYTES - len(REPLY)
    text = (f"{fact} " + FILLER * (size // len(FILLER) + 1))[:size]
    return Exchange(text, REPLY, datetime.now(UTC))


def run(cfg: Settings) -> None:
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    t = cfg.dynamodb_table
    agents = AgentRepository(db, t)
    life = LifecycleRepository(db, t, clock=clock)
    workspaces = WorkspaceRepository(db, t)
    chats = ConversationRepository(db, t, clock=clock)
    publishing = PublishingService(
        agents, life, workspaces, build_agentcore_builder(cfg, build_agentcore_tools(cfg))
    )
    runs = RunService(
        agents,
        life,
        RunRepository(db, t),
        LocalStrandsRunner(bedrock_model_factory(cfg.aws_region)),
        UsageRepository(db, t),
        usage_limits(cfg),
        harness_runners=harness_runner_factory(cfg),
        conversations=chats,
    )
    machine = build_machine_tokens(cfg)
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t13").id
    agent = agents.create(
        ws,
        AgentSpec.model_validate(
            {
                "name": "history",
                "instructions": "Answer from what the user told you earlier, in one sentence. "
                "Say 'unknown' for anything you were not told.",
                "model": {
                    "provider": "bedrock",
                    "model_id": "us.amazon.nova-2-lite-v1:0",
                    "inference": {"max_tokens": 600},
                },
                "limits": {"max_iterations": 2, "max_tokens_per_run": 20000},
            }
        ),
    )

    member = str(uuid.uuid4())

    async def ask(conversation: str) -> None:
        prepared = await runs.prepare_invoke(
            ws, member, agent.id, machine.token, as_member=False, conversation_id=conversation
        )
        text, error, tokens, stop = "", None, None, None
        async for event in runs.stream(
            prepared, "What are the team mascot and the office plant called?"
        ):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, Usage):
                tokens = (event.input_tokens, event.output_tokens)
            elif isinstance(event, RunError):
                error = event.code
        done = RunRepository(db, t).get(ws, prepared.run.id)
        stop = done.stop_reason.value if done.stop_reason else None
        record(
            "history_limit",
            sent_exchanges=len(prepared.history),
            sent_bytes=sum(e.size for e in prepared.history),
            knows_oldest_sent="Biscuit" in text,
            knows_dropped="Gerald" in text,
            reply=text.strip()[:200],
            error=error,
            stop_reason=stop,
            tokens=tokens,
            cost_micro_usd=done.cost_micro_usd,
        )

    deleted = False
    try:
        publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
        started = time.monotonic()
        d = publishing.publish(ws, agent.id, 1, actor=owner)
        record(
            "history_published", state=d.state.value, seconds=round(time.monotonic() - started, 1)
        )
        chat = chats.create(ws, member, agent.id).id
        facts = [
            "Our office plant is a fern called Gerald.",
            "Our team mascot is an otter called Biscuit.",
        ]
        for number, fact in enumerate(facts + [f"Meeting note {n}." for n in range(19)]):
            chats.lock(ws, member, chat, f"seed-{number}", clock() + timedelta(minutes=1))
            if not chats.append(ws, member, chat, f"seed-{number}", exchange(fact)):
                raise RuntimeError("seeding the conversation failed")
        asyncio.run(ask(chat))
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        deleted = True
    finally:
        if not deleted:
            publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        control = session().client("bedrock-agentcore-control")
        groups = (
            session()
            .client("logs")
            .describe_log_groups(logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/harness_")[
                "logGroups"
            ]
        )
        record(
            "history_left_over",
            harnesses=len(control.list_harnesses().get("harnesses", [])),
            log_groups=len(groups),
        )
    print(json.dumps({"done": True}))


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}")
        run(cfg.model_copy(update={"dynamodb_table": "cordin-t13"}))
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
