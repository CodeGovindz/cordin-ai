"""Task 13 live test: conversations and long-term memory through the product.

An agent with `memory: true` is published and run with the invoker's machine token under
made-up member IDs, so memory applies without a browser sign-in. Cases: a conversation
remembers earlier turns, also after a publish; facts are extracted and recalled in a new
conversation; another member and an API key get nothing; the member can delete them;
deleting the agent removes every member's facts, the harnesses and their log groups.

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t13_product.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from _common import REPO, Recorder, session, single_instance_lock
from t11_product import outputs
from t12_product import settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.workspaces import Role
from cordin.integrations.agentcore_memory import AgentCoreMemory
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
from cordin.services.conversations import ConversationService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService

RESULTS: Final = REPO / "docs" / "research" / "task-13"
record = Recorder(RESULTS)


def spec(instructions: str) -> AgentSpec:
    return AgentSpec.model_validate(
        {
            "name": "assistant",
            "instructions": instructions,
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 600},
            },
            "limits": {"max_iterations": 2, "max_tokens_per_run": 20000, "timeout_seconds": 90},
            "memory": True,
        }
    )


def wait_until(done: Callable[[], Any], timeout: int = 240) -> tuple[Any, float]:
    started = time.monotonic()
    while True:
        found = done()
        if found or time.monotonic() - started > timeout:
            return found, round(time.monotonic() - started, 1)
        time.sleep(5)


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
    data = session().client("bedrock-agentcore")
    memory = AgentCoreMemory(data=data, memory_id=str(cfg.memory_id))
    conversations = ConversationService(agents, chats, memory)
    publishing = PublishingService(
        agents,
        life,
        workspaces,
        build_agentcore_builder(cfg, build_agentcore_tools(cfg)),
        memory=memory,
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
        memory=memory,
    )
    machine = build_machine_tokens(cfg)
    control = session().client("bedrock-agentcore-control")
    logs = session().client("logs")
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t13").id
    agent = agents.create(ws, spec("You are a helpful assistant. Answer in one short sentence."))
    priya, other = str(uuid.uuid4()), str(uuid.uuid4())

    def stored() -> int:
        """Every member's records for this agent."""
        found = data.list_memory_records(
            memoryId=str(cfg.memory_id), namespacePath=f"/facts/{agent.id}/"
        )
        return len(found["memoryRecordSummaries"])

    def facts(member: str) -> list[str]:
        return [f.text for f in conversations.facts(ws, member, agent.id)]

    def raw_events() -> int:
        """Raw exchanges AWS holds for every member of this agent."""
        total = 0
        actors = data.list_actors(memoryId=str(cfg.memory_id))["actorSummaries"]
        for actor in [a["actorId"] for a in actors if a["actorId"].startswith(agent.id)]:
            where = {"memoryId": str(cfg.memory_id), "actorId": actor}
            for s in data.list_sessions(**where)["sessionSummaries"]:
                total += len(data.list_events(sessionId=s["sessionId"], **where)["events"])
        return total

    def publish(number: int) -> None:
        publishing.create_version(ws, agent.id, expected_revision=number, actor=owner)
        started = time.monotonic()
        d = publishing.publish(ws, agent.id, number, actor=owner)
        record(
            "product_published",
            version=number,
            state=d.state.value,
            reason=d.reason,
            seconds=round(time.monotonic() - started, 1),
        )

    async def ask(label: str, principal: str, conversation: str | None, message: str) -> None:
        prepared = await runs.prepare_invoke(
            ws,
            principal,
            agent.id,
            machine.token,
            as_member=False,
            conversation_id=conversation,
        )
        text, error, tokens = "", None, None
        async for event in runs.stream(prepared, message):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, Usage):
                tokens = (event.input_tokens, event.output_tokens)
            elif isinstance(event, RunError):
                error = event.code
        done = RunRepository(db, t).get(ws, prepared.run.id)
        record(
            label,
            reply=text.strip()[:200],
            error=error,
            history=len(prepared.history),
            memory=prepared.memory_actor is not None,
            tokens=tokens,
            cost_micro_usd=done.cost_micro_usd,
        )

    deleted = False
    try:
        publish(1)
        first = conversations.create(ws, priya, agent.id).id
        asyncio.run(
            ask(
                "product_turn1",
                priya,
                first,
                "My name is Priya and I work from the Pune office. I prefer metric units.",
            )
        )
        record("product_facts_before_turn2", count=len(facts(priya)))
        asyncio.run(ask("product_turn2", priya, first, "Which office do I work from?"))
        agents.replace(
            ws,
            agent.id,
            spec("You are a friendly assistant. Answer in one short sentence."),
            expected_revision=1,
        )
        publish(2)
        asyncio.run(ask("product_turn3_after_publish", priya, first, "What is my name?"))

        found, seconds = wait_until(lambda: facts(priya))
        record("product_facts", facts=found, seconds=seconds, stored_for_agent=stored())
        second = conversations.create(ws, priya, agent.id).id
        asyncio.run(ask("product_new_conversation", priya, second, "Which office do I work from?"))
        asyncio.run(ask("product_no_conversation", priya, None, "Which units do I prefer?"))
        asyncio.run(ask("product_other_member", other, None, "Which office do I work from?"))
        asyncio.run(
            ask("product_api_key", "apikey:t13", None, "Which office do I work from?"),
        )

        # Let the extraction of the runs above finish, so deleting is tested on a still set.
        time.sleep(90)
        mine = conversations.facts(ws, priya, agent.id)
        if mine:
            conversations.forget(ws, priya, agent.id, mine[0].id)
            left, seconds = wait_until(
                lambda: mine[0].id not in [f.id for f in conversations.facts(ws, priya, agent.id)]
            )
            record("product_forget_one", before=len(mine), gone=left, seconds=seconds)
        events_before = raw_events()
        conversations.forget(ws, priya, agent.id)
        empty, seconds = wait_until(lambda: not facts(priya))
        record(
            "product_forget_all",
            empty=empty,
            seconds=seconds,
            events_before=events_before,
            events_after=raw_events(),  # the other member's one exchange stays
        )

        asyncio.run(ask("product_save_again", priya, None, "My desk is on floor 4."))
        before, seconds = wait_until(stored)
        time.sleep(60)
        record(
            "product_before_delete",
            stored_for_agent=stored(),
            raw_events=raw_events(),
            seconds=seconds,
        )
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        deleted = True
        gone, seconds = wait_until(lambda: stored() == 0)
        record(
            "product_deleted",
            memory_empty=gone,
            seconds=seconds,
            stored_before=before,
            raw_events_after=raw_events(),
        )
    finally:
        if not deleted:
            publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        groups = logs.describe_log_groups(
            logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/harness_"
        )["logGroups"]
        record(
            "product_left_over",
            harnesses=len(control.list_harnesses().get("harnesses", [])),
            log_groups=len(groups),
        )
    print(json.dumps({"done": True}))


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}").model_copy(
            update={
                "dynamodb_table": "cordin-t13",
                "memory_id": outputs("cordin-dev-memory")["MemoryId"],
            }
        )
        run(cfg)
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
