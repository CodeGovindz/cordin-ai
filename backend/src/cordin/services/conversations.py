"""A principal's own conversations with an agent, and what long-term memory holds about a
member (Task 13, ADR-0014). Nobody else can read or delete either, owners included."""

import builtins
from typing import Protocol

from cordin.core.errors import ForbiddenError, NotFoundError, ServiceBusyError
from cordin.domain.conversations import Conversation, Exchange
from cordin.integrations.agentcore_memory import Fact, MemoryUnavailableError, actor_id
from cordin.repositories.agents import AgentRepository
from cordin.repositories.conversations import ConversationRepository
from cordin.repositories.run_texts import RunTextRepository


class MemoryNotConfiguredError(ServiceBusyError):
    code = "memory_unavailable"

    def __init__(self) -> None:
        super().__init__("Long-term memory needs the memory resource (cordin-<stage>-memory).")


class MemoryFailedError(ServiceBusyError):
    code = "memory_failed"

    def __init__(self) -> None:
        super().__init__("Memory could not be reached. Try again shortly.")


class MembersOnlyError(ForbiddenError):
    code = "members_only"

    def __init__(self) -> None:
        super().__init__("Long-term memory belongs to signed-in members; API keys have none.")


class FactNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Memory record not found.")


class MemoryRecords(Protocol):
    def facts(self, actor: str) -> list[Fact]: ...

    def forget(self, ids: list[str]) -> None: ...

    def forget_events(self, actor: str) -> None: ...


class ConversationService:
    def __init__(
        self,
        agents: AgentRepository,
        conversations: ConversationRepository,
        memory: MemoryRecords | None,
        texts: RunTextRepository | None = None,
    ) -> None:
        self._agents = agents
        self._conversations = conversations
        self._memory = memory
        self._texts = texts

    def create(self, tenant_id: str, principal: str, agent_id: str) -> Conversation:
        self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
        return self._conversations.create(tenant_id, principal, agent_id)

    def list(self, tenant_id: str, principal: str, agent_id: str) -> list[Conversation]:
        self._agents.get(tenant_id, agent_id)
        return self._conversations.list(tenant_id, principal, agent_id)

    def read(
        self, tenant_id: str, principal: str, agent_id: str, conversation_id: str
    ) -> tuple[Conversation, builtins.list[Exchange]]:
        self._agents.get(tenant_id, agent_id)
        found = self._conversations.get(tenant_id, principal, agent_id, conversation_id)
        return found, self._conversations.transcript(tenant_id, conversation_id)

    def delete(self, tenant_id: str, principal: str, agent_id: str, conversation_id: str) -> None:
        self._agents.get(tenant_id, agent_id)
        self._conversations.get(tenant_id, principal, agent_id, conversation_id)
        if self._texts is not None:
            # First: if this fails, the conversation is still there to delete again.
            self._texts.delete_conversation(tenant_id, agent_id, conversation_id)
        self._conversations.delete(tenant_id, principal, conversation_id)
        if self._texts is not None:
            # Again: a run that finished in between wrote its text after the first pass.
            self._texts.delete_conversation(tenant_id, agent_id, conversation_id)

    # ------------------------------------------------------------------ long-term memory

    def _actor(self, tenant_id: str, user_sub: str | None, agent_id: str) -> str:
        if user_sub is None:
            raise MembersOnlyError()
        self._agents.get(tenant_id, agent_id)
        return actor_id(agent_id, user_sub)

    def facts(self, tenant_id: str, user_sub: str | None, agent_id: str) -> builtins.list[Fact]:
        actor = self._actor(tenant_id, user_sub, agent_id)
        if self._memory is None:
            raise MemoryNotConfiguredError()
        try:
            return self._memory.facts(actor)
        except MemoryUnavailableError:
            raise MemoryFailedError() from None

    def forget(
        self, tenant_id: str, user_sub: str | None, agent_id: str, record_id: str | None = None
    ) -> None:
        """Delete one remembered fact, or everything: all facts and the raw exchanges they
        came from. Only the caller's own records are ever named to AWS."""
        actor = self._actor(tenant_id, user_sub, agent_id)
        if self._memory is None:
            raise MemoryNotConfiguredError()
        try:
            if record_id is None:
                # Before listing, so that no more facts are extracted from them.
                self._memory.forget_events(actor)
            mine = [f.id for f in self._memory.facts(actor)]
            if record_id is not None:
                if record_id not in mine:
                    raise FactNotFoundError()
                mine = [record_id]
            if mine:
                self._memory.forget(mine)
        except MemoryUnavailableError:
            raise MemoryFailedError() from None
