"""Long-term memory in AgentCore Memory (Task 13, ADR-0014).

One memory resource for the stage, with the built-in semantic strategy. Only the backend
calls it: agents get no memory permission. Each member's facts for each agent live under
their own namespace, `/facts/<agent>/<member>/`.

Reading and saving facts is best effort: a failure is logged and the run goes on.
Deleting is not: it either works or says so. AWS also keeps the raw exchanges it extracts
facts from (30 days), so clearing a member's memory deletes those too (F101).
"""

import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError

from cordin.domain.conversations import MAX_FACTS_PER_MESSAGE

logger = logging.getLogger("cordin.integrations.agentcore_memory")

_QUERY_CHARS: Final = 10_000
_TURN_CHARS: Final = 100_000
_BATCH: Final = 100


class MemoryUnavailableError(Exception):
    """AWS refused or failed a memory request that the caller asked for."""


@dataclass(frozen=True, slots=True)
class Fact:
    id: str
    text: str
    created_at: datetime


def actor_id(agent_id: str, user_sub: str) -> str:
    return f"{agent_id}/{user_sub}"


def _no_such_actor(exc: ClientError) -> bool:
    """ListSessions fails, rather than answering empty, for an actor with no events (F101).
    A missing memory resource has the same code, so the message has to be read."""
    error = exc.response.get("Error", {})
    return error.get("Code") == "ResourceNotFoundException" and str(
        error.get("Message", "")
    ).startswith("Actor ")


class AgentCoreMemory:
    def __init__(self, *, data: Any, memory_id: str) -> None:
        self._data = data  # the `bedrock-agentcore` client
        self._memory = memory_id

    @staticmethod
    def _namespace(actor: str) -> str:
        return f"/facts/{actor}/"

    def recall(self, actor: str, query: str) -> list[str]:
        """The actor's facts most relevant to `query`; none if AWS cannot be asked."""
        try:
            found = self._data.retrieve_memory_records(
                memoryId=self._memory,
                namespace=self._namespace(actor),
                searchCriteria={
                    "searchQuery": query[:_QUERY_CHARS],
                    "topK": MAX_FACTS_PER_MESSAGE,
                },
            )
        except (ClientError, BotoCoreError):
            logger.warning("recalling memory failed", exc_info=True)
            return []
        return [
            str(r["content"]["text"])
            for r in found.get("memoryRecordSummaries", [])
            if r.get("content", {}).get("text")
        ]

    def save(self, actor: str, session: str, user: str, assistant: str, at: datetime) -> None:
        """Hand a finished exchange to AWS, which extracts facts from it later."""
        try:
            self._data.create_event(
                memoryId=self._memory,
                actorId=actor,
                sessionId=session or f"run-{uuid.uuid4().hex}",
                eventTimestamp=at,
                payload=[
                    {"conversational": {"role": role, "content": {"text": text[:_TURN_CHARS]}}}
                    for role, text in (("USER", user), ("ASSISTANT", assistant))
                ],
            )
        except (ClientError, BotoCoreError):
            logger.warning("saving memory failed", exc_info=True)

    # ------------------------------------------------------------------ viewing and deleting

    def _pages(self, operation: str, key: str, **where: Any) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = getattr(self._data, operation)(
                memoryId=self._memory, **where, **({"nextToken": token} if token else {})
            )
            yield from page.get(key, [])
            token = page.get("nextToken")
            if not token:
                return

    def _records(self, **where: str) -> Iterator[dict[str, Any]]:
        return self._pages("list_memory_records", "memoryRecordSummaries", **where)

    def facts(self, actor: str) -> list[Fact]:
        try:
            found = [
                Fact(
                    id=str(r["memoryRecordId"]),
                    text=str(r.get("content", {}).get("text", "")),
                    created_at=r["createdAt"],
                )
                for r in self._records(namespace=self._namespace(actor))
            ]
        except (ClientError, BotoCoreError):
            logger.warning("listing memory failed", exc_info=True)
            raise MemoryUnavailableError() from None
        return sorted(found, key=lambda f: f.created_at, reverse=True)

    def forget(self, ids: list[str]) -> None:
        """Delete records the caller has already checked belong to the actor."""
        try:
            for start in range(0, len(ids), _BATCH):
                answer = self._data.batch_delete_memory_records(
                    memoryId=self._memory,
                    records=[{"memoryRecordId": i} for i in ids[start : start + _BATCH]],
                )
                if answer.get("failedRecords"):
                    raise MemoryUnavailableError()
        except (ClientError, BotoCoreError):
            logger.warning("deleting memory failed", exc_info=True)
            raise MemoryUnavailableError() from None

    def forget_events(self, actor: str) -> None:
        """Delete the raw exchanges AWS holds for the actor. The emptied sessions stay
        listed; they carry IDs only."""
        try:
            for found in self._pages("list_sessions", "sessionSummaries", actorId=actor):
                where = {"actorId": actor, "sessionId": found["sessionId"]}
                # Listed in full first: deleting while paging could skip events.
                ids = [
                    e["eventId"]
                    for e in self._pages("list_events", "events", includePayloads=False, **where)
                ]
                for event_id in ids:
                    self._data.delete_event(memoryId=self._memory, eventId=event_id, **where)
        except ClientError as exc:
            if _no_such_actor(exc):
                return
            logger.warning("deleting memory events failed", exc_info=True)
            raise MemoryUnavailableError() from None
        except BotoCoreError:
            logger.warning("deleting memory events failed", exc_info=True)
            raise MemoryUnavailableError() from None

    def forget_member(self, agent_id: str, member: str) -> None:
        """Delete a removed member's raw exchanges and facts for one agent."""
        actor = actor_id(agent_id, member)
        self.forget_events(actor)  # first, so that no more facts come from them
        self.forget([f.id for f in self.facts(actor)])

    def forget_agent(self, agent_id: str) -> None:
        """Delete every member's raw exchanges and facts for a deleted agent. Exchanges
        go first, so none is left to extract a fact from."""
        prefix = f"{agent_id}/"
        actors = [
            str(a["actorId"])
            for a in self._pages("list_actors", "actorSummaries")
            if str(a["actorId"]).startswith(prefix)
        ]
        for actor in actors:
            self.forget_events(actor)
        ids = [str(r["memoryRecordId"]) for r in self._records(namespacePath=f"/facts/{prefix}")]
        self.forget(ids)
