"""Task 13 spike: listing and deleting the raw events behind long-term memory.

Uses the deployed `cordin-dev-memory` resource with made-up actor IDs shaped like the
product's (`<agent>/<member>`), and deletes what it wrote.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t13_events.py
"""

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final

from botocore.exceptions import ClientError

from _common import REPO, Recorder, session, single_instance_lock
from t11_product import outputs

RESULTS: Final = REPO / "docs" / "research" / "task-13"
record = Recorder(RESULTS)


def attempt(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        answer = call()
    except ClientError as exc:
        return {"error": exc.response["Error"]["Code"], "message": exc.response["Error"]["Message"]}
    answer.pop("ResponseMetadata", None)
    return answer


def main() -> None:
    lock = single_instance_lock(RESULTS)
    data = session().client("bedrock-agentcore")
    memory = outputs("cordin-dev-memory")["MemoryId"]
    agent = f"agt_spike{uuid.uuid4().hex[:8]}"
    kept, removed = f"{agent}/{uuid.uuid4()}", f"{agent}/{uuid.uuid4()}"
    unknown = f"{agent}/{uuid.uuid4()}"

    def save(actor: str, sess: str, text: str) -> None:
        data.create_event(
            memoryId=memory,
            actorId=actor,
            sessionId=sess,
            eventTimestamp=datetime.now(UTC),
            payload=[{"conversational": {"role": "USER", "content": {"text": text}}}],
        )

    def events(actor: str, sess: str) -> dict[str, Any]:
        return attempt(
            lambda: data.list_events(
                memoryId=memory, actorId=actor, sessionId=sess, includePayloads=False
            )
        )

    def sessions(actor: str) -> dict[str, Any]:
        return attempt(lambda: data.list_sessions(memoryId=memory, actorId=actor))

    def records() -> list[dict[str, Any]]:
        found = data.list_memory_records(memoryId=memory, namespacePath=f"/facts/{agent}/")
        return list(found["memoryRecordSummaries"])

    def drop(actor: str, sess: str) -> list[dict[str, Any]]:
        return [
            attempt(
                partial(
                    data.delete_event,
                    memoryId=memory,
                    actorId=actor,
                    sessionId=sess,
                    eventId=e["eventId"],
                )
            )
            for e in events(actor, sess).get("events", [])
        ]

    record("events_unknown_actor", sessions=sessions(unknown), events=events(unknown, "s1"))
    save(kept, "s1", "I work from the Pune office.")
    save(kept, "s2", "My desk is on floor 4.")
    save(removed, "s1", "My favourite editor is Helix and I work from the Oslo office.")
    time.sleep(3)
    actors = attempt(lambda: data.list_actors(memoryId=memory))
    record(
        "events_listed",
        actors=len(actors.get("actorSummaries", [])),
        both_listed={kept, removed} <= {a["actorId"] for a in actors.get("actorSummaries", [])},
        sessions=len(sessions(kept).get("sessionSummaries", [])),
        events=len(events(kept, "s1").get("events", [])),
    )
    # Delete one actor's event at once: does a fact still come out of it?
    deleted = drop(removed, "s1")
    record(
        "events_deleted_at_once",
        deleted=len([d for d in deleted if "error" not in d]),
        events_after=events(removed, "s1"),
        sessions_after=sessions(removed),
    )
    time.sleep(120)
    found = records()
    record(
        "events_extraction",
        kept=[r["content"]["text"] for r in found if kept in str(r.get("namespaces"))],
        removed=[r["content"]["text"] for r in found if removed in str(r.get("namespaces"))],
        namespaces=sorted({n for r in found for n in r.get("namespaces", [])})[:4],
    )

    for sess in ("s1", "s2"):
        drop(kept, sess)
    if found:
        data.batch_delete_memory_records(
            memoryId=memory, records=[{"memoryRecordId": r["memoryRecordId"]} for r in found]
        )
    time.sleep(10)
    after = attempt(lambda: data.list_actors(memoryId=memory))
    record(
        "events_cleaned",
        records=len(records()),
        sessions=sessions(kept),
        actors_still_listed=len(
            [a for a in after.get("actorSummaries", []) if a["actorId"].startswith(agent)]
        ),
    )
    lock.close()


if __name__ == "__main__":
    main()
