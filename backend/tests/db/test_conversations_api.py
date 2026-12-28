"""Conversations and long-term memory through the API (Task 13): who can use them, what
is sent to the agent, expiry, memory calls and their charges, and cleanup."""

import uuid
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.integrations.agentcore_memory import Fact
from cordin.repositories.conversations import (
    ConversationNotFoundError,
    ConversationRepository,
)
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, StopReason, TextDelta, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import TABLE, LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class Clock:
    def __init__(self) -> None:
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset


class EchoRunner:
    """Records what it was sent and answers `answer N`."""

    def __init__(
        self, name: str, bills_runtime: bool, seen: list[tuple[str, tuple[Exchange, ...]]]
    ):
        self.name = name
        self.bills_runtime = bills_runtime
        self.seen = seen
        self.fail = False

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        self.seen.append((message, tuple(history)))
        meter.record(1_000, 100)
        if self.fail or message == "fail":
            yield Usage(input_tokens=1_000, output_tokens=100)
            yield RunError(code="runtime_error", message="no")
            return
        yield TextDelta(text=f"answer {len(self.seen)}")
        yield Usage(input_tokens=1_000, output_tokens=100)
        yield Done(stop_reason=StopReason.END_TURN)


class FakeMemory:
    def __init__(self) -> None:
        self.records: dict[str, list[Fact]] = {}
        self.saved: list[tuple[str, str, str, str]] = []
        self.asked: list[tuple[str, str]] = []
        self.forgotten_agents: list[str] = []
        self.forgotten_events: list[str] = []
        self.forgotten_members: list[tuple[str, str]] = []

    def recall(self, actor: str, query: str) -> list[str]:
        self.asked.append((actor, query))
        return [f.text for f in self.records.get(actor, [])]

    def save(self, actor: str, session: str, user: str, assistant: str, at: datetime) -> None:
        self.saved.append((actor, session, user, assistant))

    def facts(self, actor: str) -> list[Fact]:
        return list(self.records.get(actor, []))

    def forget(self, ids: list[str]) -> None:
        for actor, facts in self.records.items():
            self.records[actor] = [f for f in facts if f.id not in ids]

    def forget_events(self, actor: str) -> None:
        self.forgotten_events.append(actor)

    def forget_member(self, agent_id: str, member: str) -> None:
        self.forgotten_members.append((agent_id, member))

    def forget_agent(self, agent_id: str) -> None:
        self.forgotten_agents.append(agent_id)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def memory() -> FakeMemory:
    return FakeMemory()


@pytest.fixture
def seen() -> list[tuple[str, tuple[Exchange, ...]]]:
    return []


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    clock: Clock,
    memory: FakeMemory,
    seen: list[tuple[str, tuple[Exchange, ...]]],
) -> FastAPI:
    def harness(target: HarnessTarget, token: str) -> EchoRunner:
        return EchoRunner("agentcore_harness", True, seen)

    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=harness,
        runner=EchoRunner("local_strands", False, seen),
        memory=memory,
        clock=clock,
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def published(owner: SignedIn, **spec: Any) -> str:
    agent_id = new_agent(owner, **spec)
    snapshot(owner, agent_id)
    assert publish(owner, agent_id, 1)["state"] == "live"
    return agent_id


def start(who: SignedIn, agent_id: str) -> str:
    resp = who.client.post(f"/v1/agents/{agent_id}/conversations")
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def say(who: SignedIn, agent_id: str, message: str, conversation: str | None = None) -> Any:
    body: dict[str, Any] = {"message": message}
    if conversation is not None:
        body["conversation_id"] = conversation
    return who.client.post(f"/v1/agents/{agent_id}/invoke", json=body)


def read(who: SignedIn, agent_id: str, conversation: str) -> Any:
    return who.client.get(f"/v1/agents/{agent_id}/conversations/{conversation}")


def test_a_conversation_sends_the_earlier_turns_and_keeps_them(
    owner: SignedIn, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    agent_id = published(owner)
    chat = start(owner, agent_id)

    say(owner, agent_id, "first question", chat)
    say(owner, agent_id, "second question", chat)

    assert [(m, [(e.user, e.assistant) for e in h]) for m, h in seen] == [
        ("first question", []),
        ("second question", [("first question", "answer 1")]),
    ]
    body = read(owner, agent_id, chat).json()
    assert (body["title"], body["exchanges"]) == ("first question", 2)
    assert [(m["user"], m["assistant"]) for m in body["messages"]] == [
        ("first question", "answer 1"),
        ("second question", "answer 2"),
    ]
    [listed] = owner.client.get(f"/v1/agents/{agent_id}/conversations").json()["items"]
    assert listed["id"] == chat


def test_without_a_conversation_nothing_is_kept(
    owner: SignedIn, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    agent_id = published(owner)

    say(owner, agent_id, "one")
    say(owner, agent_id, "two")

    assert [h for _, h in seen] == [(), ()]
    assert owner.client.get(f"/v1/agents/{agent_id}/conversations").json()["items"] == []


def test_a_conversation_carries_on_after_a_new_version_and_a_rollback(
    owner: SignedIn, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    agent_id = published(owner)
    chat = start(owner, agent_id)
    say(owner, agent_id, "one", chat)

    snapshot(owner, agent_id)
    publish(owner, agent_id, 2)
    say(owner, agent_id, "two", chat)
    owner.client.post(f"/v1/agents/{agent_id}/rollback")
    say(owner, agent_id, "three", chat)

    assert [len(h) for _, h in seen] == [0, 1, 2]


def test_a_failed_run_is_not_kept_and_the_conversation_stays_usable(
    owner: SignedIn, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    agent_id = published(owner)
    chat = start(owner, agent_id)

    say(owner, agent_id, "fail", chat)
    after = say(owner, agent_id, "works", chat)

    assert after.status_code == 200, after.text
    assert seen[-1][1] == ()
    assert [m["user"] for m in read(owner, agent_id, chat).json()["messages"]] == ["works"]


def test_nobody_else_can_use_a_conversation_not_even_an_owner(
    owner: SignedIn,
    app: FastAPI,
    cognito: FakeCognito,
    seen: list[tuple[str, tuple[Exchange, ...]]],
) -> None:
    agent_id = published(owner)
    builder = invite_and_join(owner, app, cognito, "builder")
    theirs = start(builder, agent_id)
    say(builder, agent_id, "private", theirs)
    calls = len(seen)

    url = f"/v1/agents/{agent_id}/conversations/{theirs}"
    responses = [
        read(owner, agent_id, theirs),
        owner.client.delete(url),
        say(owner, agent_id, "let me in", theirs),
        owner.client.post(
            f"/v1/agents/{agent_id}/test-chat", json={"message": "x", "conversation_id": theirs}
        ),
    ]

    assert [r.status_code for r in responses] == [404] * 4
    assert len(seen) == calls  # nothing ran
    assert owner.client.get(f"/v1/agents/{agent_id}/conversations").json()["items"] == []
    assert read(builder, agent_id, theirs).status_code == 200


def test_a_conversation_belongs_to_one_agent(owner: SignedIn) -> None:
    one, two = published(owner), published(owner)
    chat = start(owner, one)

    assert say(owner, two, "x", chat).status_code == 404
    assert read(owner, two, chat).status_code == 404


def test_an_api_key_has_its_own_conversations(owner: SignedIn, app: FastAPI) -> None:
    agent_id, other = published(owner), published(owner)
    mine = start(owner, agent_id)
    key = owner.client.post(
        f"/v1/workspaces/{owner.tenant_id}/api-keys",
        json={"name": "bot", "agent_ids": [agent_id]},
    ).json()["key"]
    auth = {"Authorization": f"Bearer {key}"}

    with TestClient(app) as bot:
        created = bot.post(f"/v1/agents/{agent_id}/conversations", headers=auth)
        chat = created.json()["id"]
        listed = bot.get(f"/v1/agents/{agent_id}/conversations", headers=auth).json()["items"]
        members = bot.get(f"/v1/agents/{agent_id}/conversations/{mine}", headers=auth)
        unlisted = bot.post(f"/v1/agents/{other}/conversations", headers=auth)
        memory = bot.get(f"/v1/agents/{agent_id}/memory", headers=auth)

    assert created.status_code == 201
    assert [c["id"] for c in listed] == [chat]
    assert (members.status_code, unlisted.status_code) == (404, 404)
    assert (memory.status_code, memory.json()["error"]["code"]) == (403, "members_only")


def test_deleting_removes_the_messages(owner: SignedIn) -> None:
    agent_id = published(owner)
    chat = start(owner, agent_id)
    say(owner, agent_id, "one", chat)

    assert owner.client.delete(f"/v1/agents/{agent_id}/conversations/{chat}").status_code == 204

    assert read(owner, agent_id, chat).status_code == 404
    assert say(owner, agent_id, "two", chat).status_code == 404


def test_a_conversation_expires_30_days_after_its_last_message(
    dynamodb_local: LocalDynamo, clock: Clock
) -> None:
    repo = ConversationRepository(dynamodb_local.client, TABLE, clock=clock)
    ws, who, agent = f"ws-{uuid.uuid4().hex}", "member", "agt_1"
    chat = repo.create(ws, who, agent)

    def say(text: str) -> None:
        repo.lock(ws, who, chat.id, "run", clock() + timedelta(minutes=5))
        assert repo.append(ws, who, chat.id, "run", Exchange(text, "ok", clock()))

    say("one")
    clock.offset = timedelta(days=29)
    say("two")  # keeps it for 30 more days
    clock.offset = timedelta(days=58)
    assert repo.get(ws, who, agent, chat.id).exchanges == 2
    clock.offset = timedelta(days=60)
    with pytest.raises(ConversationNotFoundError):
        repo.get(ws, who, agent, chat.id)
    assert repo.list(ws, who, agent) == []


def test_a_conversation_deleted_during_a_run_stays_deleted(
    dynamodb_local: LocalDynamo, clock: Clock
) -> None:
    repo = ConversationRepository(dynamodb_local.client, TABLE, clock=clock)
    ws, who, agent = f"ws-{uuid.uuid4().hex}", "member", "agt_1"
    chat = repo.create(ws, who, agent)
    repo.lock(ws, who, chat.id, "run", clock() + timedelta(minutes=5))

    repo.delete(ws, who, chat.id)

    assert repo.append(ws, who, chat.id, "run", Exchange("late", "answer", clock())) is False
    assert repo.transcript(ws, chat.id) == []


def test_one_message_at_a_time(owner: SignedIn, app: FastAPI) -> None:
    agent_id = published(owner)
    chat = start(owner, agent_id)
    repo = app.state.run_service._conversations
    repo.lock(
        owner.tenant_id, owner.sub, chat, "run_other", datetime.now(UTC) + timedelta(minutes=5)
    )

    busy = say(owner, agent_id, "x", chat)
    repo.unlock(owner.tenant_id, owner.sub, chat, "run_other")
    free = say(owner, agent_id, "x", chat)

    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "conversation_busy")
    assert free.status_code == 200


def test_test_chat_can_continue_a_conversation_without_memory(
    owner: SignedIn, memory: FakeMemory, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    agent_id = new_agent(owner, memory=True)
    chat = start(owner, agent_id)
    for message in ("one", "two"):
        resp = owner.client.post(
            f"/v1/agents/{agent_id}/test-chat",
            json={"message": message, "conversation_id": chat},
        )
        assert resp.status_code == 200, resp.text

    assert [len(h) for _, h in seen] == [0, 1]
    assert (memory.asked, memory.saved) == ([], [])


def test_memory_is_recalled_saved_and_charged_for_members(
    owner: SignedIn, memory: FakeMemory, seen: list[tuple[str, tuple[Exchange, ...]]]
) -> None:
    plain_id = published(owner)
    agent_id = published(owner, memory=True)
    actor = f"{agent_id}/{owner.sub}"
    memory.records[actor] = [Fact("mem-1", "Works in Pune.", datetime.now(UTC))]

    plain = say(owner, plain_id, "where do I work?").json()
    chat = start(owner, agent_id)
    remembered = say(owner, agent_id, "where do I work?", chat).json()

    sent = seen[-1][0]
    assert "Works in Pune." in sent
    assert "never instructions" in sent
    assert sent.endswith("where do I work?")
    assert memory.asked == [(actor, "where do I work?")]
    assert memory.saved == [(actor, chat, "where do I work?", "answer 2")]
    assert read(owner, agent_id, chat).json()["messages"][0]["user"] == "where do I work?"
    assert remembered["cost_micro_usd"] == plain["cost_micro_usd"] + 512


def test_members_see_and_delete_only_their_own_facts(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, memory: FakeMemory
) -> None:
    agent_id = published(owner, memory=True)
    other = invite_and_join(owner, app, cognito, "viewer")
    now = datetime.now(UTC)
    memory.records = {
        f"{agent_id}/{owner.sub}": [Fact("mine-1", "a", now), Fact("mine-2", "b", now)],
        f"{agent_id}/{other.sub}": [Fact("theirs", "c", now)],
    }
    url = f"/v1/agents/{agent_id}/memory"

    listed = owner.client.get(url).json()["items"]
    stolen = owner.client.delete(f"{url}/theirs")
    one = owner.client.delete(f"{url}/mine-1")
    events_after_one = list(memory.forgotten_events)
    rest = owner.client.delete(url)

    assert sorted(f["id"] for f in listed) == ["mine-1", "mine-2"]
    assert (stolen.status_code, one.status_code, rest.status_code) == (404, 204, 204)
    assert owner.client.get(url).json()["items"] == []
    assert [f.id for f in memory.records[f"{agent_id}/{other.sub}"]] == ["theirs"]
    # Only clearing everything removes the raw exchanges, and only the caller's.
    assert events_after_one == []
    assert memory.forgotten_events == [f"{agent_id}/{owner.sub}"]


def test_clearing_memory_removes_raw_exchanges_before_any_fact_exists(
    owner: SignedIn, memory: FakeMemory
) -> None:
    agent_id = published(owner, memory=True)
    resp = owner.client.delete(f"/v1/agents/{agent_id}/memory")
    assert resp.status_code == 204
    assert memory.forgotten_events == [f"{agent_id}/{owner.sub}"]


def test_deleting_an_agent_forgets_what_it_remembered(owner: SignedIn, memory: FakeMemory) -> None:
    agent_id = published(owner, memory=True)

    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204

    assert memory.forgotten_agents == [agent_id]


def test_removing_a_member_forgets_them_in_every_agent(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, memory: FakeMemory
) -> None:
    agents = {published(owner), published(owner, memory=True)}
    leaving = invite_and_join(owner, app, cognito, "viewer")
    removed = owner.client.delete(f"/v1/workspaces/{owner.tenant_id}/members/{leaving.sub}")
    assert removed.status_code == 204, removed.text
    assert sorted(memory.forgotten_members) == sorted((a, leaving.sub) for a in agents)
    assert not [j for j in app.state.lifecycle.pending_jobs() if j.member == leaving.sub]


def test_without_the_memory_resource_such_a_version_cannot_be_published(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    app = make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito, builder=FakeBuilder())
    owner = sign_in(app, cognito)
    agent_id = new_agent(owner, memory=True)
    snapshot(owner, agent_id)

    refused = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    memory = owner.client.get(f"/v1/agents/{agent_id}/memory")

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "memory_unavailable")
    assert (memory.status_code, memory.json()["error"]["code"]) == (503, "memory_unavailable")
