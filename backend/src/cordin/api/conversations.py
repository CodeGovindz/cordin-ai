"""Conversations and long-term memory (Task 13, ADR-0014). Each caller reaches only their
own.

    POST   /v1/agents/{agent}/conversations                 start one
    GET    /v1/agents/{agent}/conversations                 yours, newest first
    GET    /v1/agents/{agent}/conversations/{id}            with its messages
    DELETE /v1/agents/{agent}/conversations/{id}
    GET    /v1/agents/{agent}/memory                        what is remembered about you
    DELETE /v1/agents/{agent}/memory                        forget all of it
    DELETE /v1/agents/{agent}/memory/{record}               forget one fact

Send `conversation_id` with `invoke` or `test-chat` to continue a conversation.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Path, Request
from pydantic import BaseModel

from cordin.api.agents import AgentId
from cordin.api.security import AgentInvoker, Invoker
from cordin.core.errors import ErrorResponse
from cordin.domain.conversations import (
    CONVERSATION_ID_PATTERN,
    RECORD_ID_PATTERN,
    Conversation,
    Exchange,
)
from cordin.repositories.agents import AgentNotFoundError
from cordin.services.conversations import ConversationService

router = APIRouter(tags=["conversations"])

ConversationId = Annotated[str, Path(pattern=CONVERSATION_ID_PATTERN)]
_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (401, 403, 404, 503)
}


class ConversationView(BaseModel):
    id: str
    agent_id: str
    title: str
    exchanges: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, c: Conversation) -> "ConversationView":
        return cls(
            id=c.id,
            agent_id=c.agent_id,
            title=c.title,
            exchanges=c.exchanges,
            created_at=c.created_at,
            updated_at=c.updated_at,
        )


class ConversationList(BaseModel):
    items: list[ConversationView]


class ExchangeView(BaseModel):
    user: str
    assistant: str
    at: datetime


class ConversationDetail(ConversationView):
    messages: list[ExchangeView]


class FactView(BaseModel):
    id: str
    text: str
    created_at: datetime


class FactList(BaseModel):
    items: list[FactView]


def _service(request: Request) -> ConversationService:
    service: ConversationService = request.app.state.conversations
    return service


def _allowed(invoker: Invoker, agent_id: str) -> Invoker:
    if invoker.api_key is not None and agent_id not in invoker.api_key.agent_ids:
        raise AgentNotFoundError()  # do not reveal agents the key may not use
    return invoker


def _member(invoker: Invoker) -> str | None:
    return invoker.session.user_sub if invoker.session is not None else None


@router.post(
    "/v1/agents/{agent_id}/conversations", status_code=HTTPStatus.CREATED, responses=_errors
)
async def create_conversation(
    agent_id: AgentId, invoker: AgentInvoker, request: Request
) -> ConversationView:
    who = _allowed(invoker, agent_id)
    found = await anyio.to_thread.run_sync(
        _service(request).create, who.workspace_id, who.principal, agent_id
    )
    return ConversationView.of(found)


@router.get("/v1/agents/{agent_id}/conversations", responses=_errors)
async def list_conversations(
    agent_id: AgentId, invoker: AgentInvoker, request: Request
) -> ConversationList:
    who = _allowed(invoker, agent_id)
    found = await anyio.to_thread.run_sync(
        _service(request).list, who.workspace_id, who.principal, agent_id
    )
    return ConversationList(items=[ConversationView.of(c) for c in found])


@router.get("/v1/agents/{agent_id}/conversations/{conversation_id}", responses=_errors)
async def get_conversation(
    agent_id: AgentId, conversation_id: ConversationId, invoker: AgentInvoker, request: Request
) -> ConversationDetail:
    who = _allowed(invoker, agent_id)
    found, exchanges = await anyio.to_thread.run_sync(
        _service(request).read, who.workspace_id, who.principal, agent_id, conversation_id
    )
    return ConversationDetail(
        **ConversationView.of(found).model_dump(), messages=[_message(e) for e in exchanges]
    )


def _message(e: Exchange) -> ExchangeView:
    return ExchangeView(user=e.user, assistant=e.assistant, at=e.at)


@router.delete(
    "/v1/agents/{agent_id}/conversations/{conversation_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
async def delete_conversation(
    agent_id: AgentId, conversation_id: ConversationId, invoker: AgentInvoker, request: Request
) -> None:
    who = _allowed(invoker, agent_id)
    await anyio.to_thread.run_sync(
        _service(request).delete, who.workspace_id, who.principal, agent_id, conversation_id
    )


@router.get("/v1/agents/{agent_id}/memory", responses=_errors)
async def get_memory(agent_id: AgentId, invoker: AgentInvoker, request: Request) -> FactList:
    who = _allowed(invoker, agent_id)
    found = await anyio.to_thread.run_sync(
        _service(request).facts, who.workspace_id, _member(who), agent_id
    )
    return FactList(items=[FactView(id=f.id, text=f.text, created_at=f.created_at) for f in found])


@router.delete("/v1/agents/{agent_id}/memory", status_code=HTTPStatus.NO_CONTENT, responses=_errors)
async def clear_memory(agent_id: AgentId, invoker: AgentInvoker, request: Request) -> None:
    who = _allowed(invoker, agent_id)
    await anyio.to_thread.run_sync(
        _service(request).forget, who.workspace_id, _member(who), agent_id
    )


@router.delete(
    "/v1/agents/{agent_id}/memory/{record_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=_errors,
)
async def delete_fact(
    agent_id: AgentId,
    record_id: Annotated[str, Path(pattern=RECORD_ID_PATTERN)],
    invoker: AgentInvoker,
    request: Request,
) -> None:
    who = _allowed(invoker, agent_id)
    await anyio.to_thread.run_sync(
        _service(request).forget, who.workspace_id, _member(who), agent_id, record_id
    )
