"""Test chat (Server-Sent Events) and run lookup.

Each SSE message is `event: <type>` plus `data: <json>` with the same `type` inside, so
clients can use either EventSource listeners or a single JSON parser.
"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Path, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from cordin.api.agents import AgentId
from cordin.api.security import AgentTester, RunReader
from cordin.core.errors import ErrorResponse
from cordin.domain.runs import RUN_ID_PATTERN, Run, RunKind, RunStatus, StopReason
from cordin.repositories.runs import RunRepository
from cordin.runners.events import RunEvent
from cordin.services.test_chat import TestChatService

router = APIRouter(tags=["runs"])

_event_adapter: TypeAdapter[RunEvent] = TypeAdapter(RunEvent)
_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
}
_start_errors: dict[int | str, dict[str, Any]] = {
    **_errors,
    429: {
        "model": ErrorResponse,
        "description": "budget_exceeded, too_many_active_runs or rate_limited",
    },
    503: {"model": ErrorResponse, "description": "busy: usage changed concurrently; retry"},
}


class TestChatRequest(BaseModel):
    __test__ = False
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    message: str = Field(min_length=1, max_length=10_000)


class RunResponse(BaseModel):
    id: str
    agent_id: str
    agent_revision: int
    kind: RunKind
    status: RunStatus
    stop_reason: StopReason | None
    error_code: str | None
    input_tokens: int
    output_tokens: int
    cost_micro_usd: int
    usage_estimated: bool
    started_by: str | None
    started_at: datetime
    ended_at: datetime | None

    @classmethod
    def of(cls, run: Run) -> "RunResponse":
        return cls.model_validate(run.model_dump(exclude={"tenant_id", "runner"}))


def sse(event: Any) -> bytes:
    payload = _event_adapter.dump_json(event).decode()
    return f"event: {event.type}\ndata: {payload}\n\n".encode()


def _service(request: Request) -> TestChatService:
    service: TestChatService = request.app.state.test_chat
    return service


def _runs(request: Request) -> RunRepository:
    repo: RunRepository = request.app.state.run_repository
    return repo


@router.post(
    "/v1/agents/{agent_id}/test-chat",
    responses={
        **_start_errors,
        200: {"content": {"text/event-stream": {}}, "description": "Stream of run events"},
    },
    response_class=StreamingResponse,
)
async def test_chat(
    agent_id: AgentId, body: TestChatRequest, access: AgentTester, request: Request
) -> StreamingResponse:
    service = _service(request)
    prepared = await service.prepare(access.workspace_id, access.session.user_sub, agent_id)

    async def body_stream() -> AsyncIterator[bytes]:
        async for event in service.stream(prepared, body.message):
            yield sse(event)

    return StreamingResponse(
        body_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/v1/runs/{run_id}", responses=_errors)
async def get_run(
    run_id: Annotated[str, Path(pattern=RUN_ID_PATTERN)], tenant: RunReader, request: Request
) -> RunResponse:
    run = await anyio.to_thread.run_sync(_runs(request).get, tenant, run_id)
    return RunResponse.of(run)
