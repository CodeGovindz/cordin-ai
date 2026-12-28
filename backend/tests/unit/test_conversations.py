"""What is sent and stored of a conversation, the harness request with history, and the
AgentCore Memory calls (Task 13)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import (
    MAX_HISTORY_BYTES,
    MAX_HISTORY_EXCHANGES,
    MAX_STORED_BYTES,
    Exchange,
    history_window,
    stored_exchanges,
    title_of,
    with_facts,
)
from cordin.domain.lifecycle import spec_hash
from cordin.integrations.agentcore_memory import (
    AgentCoreMemory,
    MemoryUnavailableError,
    actor_id,
)
from cordin.runners.harness import HarnessTarget, invoke_request
from tests.support.agents import make_spec

NOW = datetime(2026, 12, 27, tzinfo=UTC)


def exchange(n: int, size: int = 1) -> Exchange:
    return Exchange(user=f"q{n}", assistant="a" * size, at=NOW)


def test_the_newest_whole_exchanges_are_sent() -> None:
    many = [exchange(n) for n in range(MAX_HISTORY_EXCHANGES + 5)]

    sent = history_window(many)

    assert len(sent) == MAX_HISTORY_EXCHANGES
    assert (sent[0].user, sent[-1].user) == ("q5", f"q{MAX_HISTORY_EXCHANGES + 4}")


def test_large_exchanges_are_dropped_whole() -> None:
    big = MAX_HISTORY_BYTES // 2

    assert [e.user for e in history_window([exchange(1, big), exchange(2, big)])] == ["q2"]
    assert history_window([exchange(1, MAX_HISTORY_BYTES + 1)]) == ()


def test_storage_drops_the_oldest_beyond_its_limit() -> None:
    big = MAX_STORED_BYTES // 2

    kept = stored_exchanges([exchange(1, big), exchange(2, big), exchange(3, 10)])

    assert [e.user for e in kept] == ["q2", "q3"]


def test_titles_and_facts() -> None:
    assert title_of("  two\nlines " + "x" * 200)[:10] == "two lines "
    assert len(title_of("x" * 200)) == 80
    assert with_facts("hi", []) == "hi"
    sent = with_facts("hi", ["likes\nmetric " + "y" * 900] + ["f"] * 9)
    lines = sent.split("\n")
    assert sum(line.startswith("- ") for line in lines) == 5
    assert max(len(line) for line in lines if line.startswith("- ")) == 502
    assert lines[-1] == "hi"


def test_history_goes_before_the_message_alternating_from_the_user() -> None:
    target = HarnessTarget(harness_arn="arn", endpoint="DEFAULT")

    request = invoke_request(target, "s", "now", [exchange(1), exchange(2)])

    assert set(request) == {"harnessArn", "qualifier", "runtimeSessionId", "messages"}
    assert [(m["role"], m["content"][0]["text"]) for m in request["messages"]] == [
        ("user", "q1"),
        ("assistant", "a"),
        ("user", "q2"),
        ("assistant", "a"),
        ("user", "now"),
    ]


def test_specs_without_memory_keep_their_hashes() -> None:
    plain = make_spec()

    assert "memory" not in plain.model_dump()
    on = AgentSpec.model_validate({**plain.model_dump(), "memory": True})
    assert on.model_dump()["memory"] is True
    assert spec_hash(on) != spec_hash(plain)


class FakeData:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = False
        self.pages: list[list[dict[str, Any]]] = []
        self.failed_records: list[dict[str, Any]] = []
        self.actors: list[str] = []
        self.events: dict[tuple[str, str], list[str]] = {}
        self.session_error: str | None = None

    def _call(self, name: str, kw: dict[str, Any]) -> None:
        self.calls.append((name, kw))
        if self.fail:
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "x"}}, name)

    def retrieve_memory_records(self, **kw: Any) -> dict[str, Any]:
        self._call("retrieve", kw)
        return {"memoryRecordSummaries": [{"content": {"text": "fact"}}, {"content": {}}]}

    def create_event(self, **kw: Any) -> None:
        self._call("event", kw)

    def list_memory_records(self, **kw: Any) -> dict[str, Any]:
        self._call("list", kw)
        page = int(kw.get("nextToken", 0))
        records = self.pages[page] if self.pages else []
        more = {"nextToken": str(page + 1)} if page + 1 < len(self.pages) else {}
        return {"memoryRecordSummaries": records, **more}

    def batch_delete_memory_records(self, **kw: Any) -> dict[str, Any]:
        self._call("delete", kw)
        return {"failedRecords": self.failed_records}

    def list_actors(self, **kw: Any) -> dict[str, Any]:
        self._call("actors", kw)
        return {"actorSummaries": [{"actorId": a} for a in self.actors]}

    def list_sessions(self, **kw: Any) -> dict[str, Any]:
        self._call("sessions", kw)
        found = [s for a, s in self.events if a == kw["actorId"]]
        if self.session_error or not found:
            message = self.session_error or f"Actor {kw['actorId']} not found"
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": message}},
                "ListSessions",
            )
        return {"sessionSummaries": [{"sessionId": s} for s in found]}

    def list_events(self, **kw: Any) -> dict[str, Any]:
        self._call("events", kw)
        ids = self.events[(kw["actorId"], kw["sessionId"])]
        page = int(kw.get("nextToken", 0))  # two events a page
        more = {"nextToken": str(page + 1)} if (page + 1) * 2 < len(ids) else {}
        return {"events": [{"eventId": i} for i in ids[page * 2 : page * 2 + 2]], **more}

    def delete_event(self, **kw: Any) -> None:
        self._call("delete_event", kw)

    def named(self, op: str) -> list[dict[str, Any]]:
        return [kw for name, kw in self.calls if name == op]


def memory(data: FakeData) -> AgentCoreMemory:
    return AgentCoreMemory(data=data, memory_id="cordin_dev_memory-abcdefghij")


def test_each_member_and_agent_has_a_namespace() -> None:
    data = FakeData()

    facts = memory(data).recall(actor_id("agt_1", "sub-1"), "q" * 20_000)
    memory(data).save("agt_1/sub-1", "cnv_1", "hello", "hi", NOW)

    assert facts == ["fact"]
    [asked] = data.named("retrieve")
    assert asked["namespace"] == "/facts/agt_1/sub-1/"
    assert len(asked["searchCriteria"]["searchQuery"]) == 10_000
    [event] = data.named("event")
    assert (event["actorId"], event["sessionId"]) == ("agt_1/sub-1", "cnv_1")
    assert [p["conversational"]["role"] for p in event["payload"]] == ["USER", "ASSISTANT"]


def test_a_run_goes_on_when_memory_fails_but_managing_it_says_so() -> None:
    data = FakeData()
    data.fail = True

    assert memory(data).recall("a/b", "q") == []
    memory(data).save("a/b", "s", "u", "a", NOW)  # no error
    with pytest.raises(MemoryUnavailableError):
        memory(data).facts("a/b")
    with pytest.raises(MemoryUnavailableError):
        memory(data).forget(["mem-1"])


def test_forgetting_an_agent_deletes_every_page_in_batches() -> None:
    data = FakeData()
    data.pages = [
        [{"memoryRecordId": f"mem-{i}"} for i in range(100)],
        [{"memoryRecordId": "mem-last"}],
    ]

    memory(data).forget_agent("agt_1")

    assert data.named("list")[0]["namespacePath"] == "/facts/agt_1/"
    assert [len(d["records"]) for d in data.named("delete")] == [100, 1]


def test_every_event_of_an_actor_is_deleted() -> None:
    data = FakeData()
    data.events = {("agt_1/a", "s1"): ["e1", "e2", "e3"], ("agt_1/a", "s2"): ["e4"]}
    data.events[("agt_1/b", "s1")] = ["theirs"]
    memory(data).forget_events("agt_1/a")
    gone = [(d["sessionId"], d["eventId"]) for d in data.named("delete_event")]
    assert gone == [("s1", "e1"), ("s1", "e2"), ("s1", "e3"), ("s2", "e4")]
    assert {d["actorId"] for d in data.named("delete_event")} == {"agt_1/a"}
    assert all(kw["includePayloads"] is False for kw in data.named("events"))


def test_an_actor_without_events_is_fine_but_a_missing_memory_is_not() -> None:
    data = FakeData()
    memory(data).forget_events("agt_1/nobody")  # no error
    data.session_error = "Memory not found"
    with pytest.raises(MemoryUnavailableError):
        memory(data).forget_events("agt_1/nobody")


def test_forgetting_an_agent_deletes_only_its_own_members_events() -> None:
    data = FakeData()
    data.actors = ["agt_1/a", "agt_1/b", "agt_12/c"]
    data.events = {(a, "s"): [f"e-{a}"] for a in data.actors}
    memory(data).forget_agent("agt_1")
    assert [d["actorId"] for d in data.named("delete_event")] == ["agt_1/a", "agt_1/b"]


def test_forgetting_a_member_deletes_their_events_and_facts_for_the_agent() -> None:
    data = FakeData()
    data.events = {("agt_1/a", "s"): ["e1"], ("agt_1/b", "s"): ["theirs"]}
    data.pages = [[{"memoryRecordId": "mem-1", "createdAt": NOW}]]
    memory(data).forget_member("agt_1", "a")
    assert [d["eventId"] for d in data.named("delete_event")] == ["e1"]
    assert data.named("list")[0]["namespace"] == "/facts/agt_1/a/"
    assert data.named("delete")[0]["records"] == [{"memoryRecordId": "mem-1"}]


def test_a_record_that_could_not_be_deleted_is_an_error() -> None:
    data = FakeData()
    data.failed_records = [{"memoryRecordId": "mem-1"}]

    with pytest.raises(MemoryUnavailableError):
        memory(data).forget(["mem-1"])
