"""Test chat and invoke (Server-Sent Events or JSON), and run lookup.

Each SSE message is `event: <type>` plus `data: <json>` with the same `type` inside, so
clients can use either EventSource listeners or a single JSON parser.
"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from cordin.api.agents import AgentId
from cordin.api.security import (
    AgentInvoker,
    AgentTester,
    Invoker,
    RunReader,
    RunViewer,
    WorkspaceAccess,
    auth_service,
)
from cordin.core.errors import ErrorResponse, ForbiddenError, NotFoundError
from cordin.core.sse import keep_alive
from cordin.domain.conversations import CONVERSATION_ID_PATTERN
from cordin.domain.history import ToolUse
from cordin.domain.lifecycle import DEPLOYMENT_ID_PATTERN
from cordin.domain.runs import RUN_ID_PATTERN, Run, RunKind, RunStatus, StopReason
from cordin.domain.workspaces import Role
from cordin.repositories.agents import AgentNotFoundError
from cordin.repositories.run_texts import RunTextRepository
from cordin.repositories.runs import RunPage, RunRepository
from cordin.runners.events import ConsentRequired, RunError, RunEvent, TextDelta
from cordin.services.runs import PreparedRun, RunService, TokenProvider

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


class ChatRequest(TestChatRequest):
    conversation_id: str | None = Field(
        default=None,
        pattern=CONVERSATION_ID_PATTERN,
        description="Continue one of your conversations with this agent",
    )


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
    deployment_id: str | None
    version: int | None
    started_at: datetime
    ended_at: datetime | None

    @classmethod
    def of(cls, run: Run) -> "RunResponse":
        return cls.model_validate(run.model_dump(exclude={"tenant_id", "runner"}))


class RunErrorBody(BaseModel):
    code: str
    message: str


class ConsentView(BaseModel):
    connector: str
    url: str = Field(description="The Consent Portal: sign in and choose Connect, then retry")


class InvokeResponse(BaseModel):
    run_id: str
    agent_id: str
    version: int | None
    deployment_id: str | None
    status: RunStatus
    stop_reason: StopReason | None
    error: RunErrorBody | None
    text: str
    input_tokens: int
    output_tokens: int
    cost_micro_usd: int
    usage_estimated: bool
    consent_required: list[ConsentView] = Field(
        default_factory=list, description="Accounts the member must connect first"
    )


def sse(event: Any) -> bytes:
    payload = _event_adapter.dump_json(event).decode()
    return f"event: {event.type}\ndata: {payload}\n\n".encode()


def _service(request: Request) -> RunService:
    service: RunService = request.app.state.run_service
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
    agent_id: AgentId, body: ChatRequest, access: AgentTester, request: Request
) -> StreamingResponse:
    service = _service(request)
    prepared = await service.prepare_test_chat(
        access.workspace_id, access.session.user_sub, agent_id, body.conversation_id
    )
    return _event_stream(request, service, prepared, body.message)


def _token_provider(request: Request, invoker: Invoker) -> TokenProvider | None:
    """The member's token for this workspace, which only agents with per-user
    connectors are sent (ADR-0016). API keys have none."""
    session = invoker.session
    if session is None:
        return None
    auth = auth_service(request)
    return lambda: auth.workspace_access_token(session, invoker.workspace_id)


class RunList(BaseModel):
    items: list[RunResponse]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next page.")


class RunTranscript(BaseModel):
    run_id: str
    conversation_id: str | None
    message: str
    answer: str
    tools: list[ToolUse] = Field(description="Tool calls in order, with shortened text")
    tool_calls_left_out: int
    answer_cut: bool = Field(description="True if only the start of the answer was kept")
    kept_until: datetime


class RunTextPrivateError(ForbiddenError):
    code = "run_text_private"

    def __init__(self) -> None:
        super().__init__(
            "Only the person who ran this can read what it said. Owners can read runs made "
            "with API keys."
        )


class RunTextNotFoundError(NotFoundError):
    code = "run_text_not_found"

    def __init__(self) -> None:
        super().__init__(
            "No text is kept for this run: the agent did not record runs, or 30 days passed."
        )


def _may_read_text(run: Run, access: WorkspaceAccess) -> bool:
    if run.started_by == access.session.user_sub:
        return True
    by_key = (run.started_by or "").startswith("apikey:")
    return by_key and access.role is Role.OWNER


@router.get("/v1/agents/{agent_id}/runs", responses=_errors)
async def list_runs(
    agent_id: AgentId,
    tenant: RunReader,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> RunList:
    """The agent's runs of the last 90 days, newest first, without their text."""

    def read() -> RunPage:
        request.app.state.agent_repository.get(tenant, agent_id)  # 404 for an unknown agent
        return _runs(request).list_for_agent(tenant, agent_id, limit=limit, cursor=cursor)

    page = await anyio.to_thread.run_sync(read)
    return RunList(items=[RunResponse.of(r) for r in page.items], next_cursor=page.next_cursor)


@router.get("/v1/runs/{run_id}/transcript", responses=_errors)
async def get_run_transcript(
    run_id: Annotated[str, Path(pattern=RUN_ID_PATTERN)],
    access: RunViewer,
    request: Request,
) -> RunTranscript:
    """What the run was asked, what it answered and which tools it called."""

    def read() -> RunTranscript:
        run = _runs(request).get(access.workspace_id, run_id)
        # Before looking: others learn nothing about what is or is not kept.
        if not _may_read_text(run, access):
            raise RunTextPrivateError()
        texts: RunTextRepository = request.app.state.run_texts
        found = texts.get(access.workspace_id, run.agent_id, run.id)
        if found is None:
            raise RunTextNotFoundError()
        text, until = found
        return RunTranscript(
            run_id=run.id,
            **text.model_dump(),
            kept_until=datetime.fromtimestamp(until, tz=UTC),
        )

    return await anyio.to_thread.run_sync(read)


def _event_stream(
    request: Request, service: RunService, prepared: PreparedRun, message: str
) -> StreamingResponse:
    async def body_stream() -> AsyncGenerator[bytes, None]:
        # aclosing: closing this stream closes the run's, which records its outcome.
        async with aclosing(service.stream(prepared, message)) as events:
            async for event in events:
                yield sse(event)

    every = request.app.state.settings.stream_keepalive_seconds
    return StreamingResponse(
        body_stream() if every is None else keep_alive(body_stream(), every),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/v1/agents/{agent_id}/deployments/{deployment_id}/test-chat",
    responses={
        **_start_errors,
        409: {"model": ErrorResponse, "description": "deployment_not_testable"},
        200: {"content": {"text/event-stream": {}}, "description": "Stream of run events"},
    },
    response_class=StreamingResponse,
)
async def test_deployment(
    agent_id: AgentId,
    deployment_id: Annotated[str, Path(pattern=DEPLOYMENT_ID_PATTERN)],
    body: TestChatRequest,
    access: AgentTester,
    request: Request,
) -> StreamingResponse:
    """Chat with the candidate deployment while it awaits approval, with its real tools.
    Test chat on the draft (`/test-chat`) runs without tools."""
    service = _service(request)
    session = access.session
    prepared = await service.prepare_deployment_test(
        access.workspace_id,
        session.user_sub,
        agent_id,
        deployment_id,
        # Asked for only if the agent has per-user connectors.
        lambda: auth_service(request).workspace_access_token(session, access.workspace_id),
    )
    return _event_stream(request, service, prepared, body.message)


@router.post(
    "/v1/agents/{agent_id}/invoke",
    response_model=InvokeResponse,
    responses={
        **_start_errors,
        409: {"model": ErrorResponse, "description": "agent_not_published or conversation_busy"},
        200: {
            "content": {"text/event-stream": {}},
            "description": "The run's result as JSON, or its events with "
            "`Accept: text/event-stream`",
        },
    },
)
async def invoke(
    agent_id: AgentId,
    body: ChatRequest,
    invoker: AgentInvoker,
    request: Request,
    accept: Annotated[str | None, Header(max_length=200)] = None,
) -> Response:
    """Run the agent's live deployment. Signed-in members of any role, or an API key
    that lists this agent (`Authorization: Bearer ck_...`)."""
    if invoker.api_key is not None and agent_id not in invoker.api_key.agent_ids:
        raise AgentNotFoundError()  # do not reveal agents the key may not use
    service = _service(request)
    streaming = accept is not None and "text/event-stream" in accept
    prepared = await service.prepare_invoke(
        invoker.workspace_id,
        invoker.principal,
        agent_id,
        _token_provider(request, invoker),
        as_member=invoker.session is not None,
        conversation_id=body.conversation_id,
        one_reply=not streaming,
    )
    if streaming:
        return _event_stream(request, service, prepared, body.message)
    text: list[str] = []
    error: RunErrorBody | None = None
    consent: list[ConsentView] = []
    # aclosing: if the client goes away mid-run, the stream's cleanup (which records the
    # outcome and settles usage) runs now, not when the generator is garbage-collected.
    async with aclosing(service.stream(prepared, body.message)) as events:
        async for event in events:
            if isinstance(event, TextDelta):
                text.append(event.text)
            elif isinstance(event, ConsentRequired):
                consent.append(ConsentView(connector=event.connector, url=event.url))
            elif isinstance(event, RunError):
                error = RunErrorBody(code=event.code, message=event.message)
    # The stream has ended, so the run's outcome (and cost) is recorded.
    run = await anyio.to_thread.run_sync(_runs(request).get, invoker.workspace_id, prepared.run.id)
    result = InvokeResponse(
        run_id=run.id,
        agent_id=run.agent_id,
        version=run.version,
        deployment_id=run.deployment_id,
        status=run.status,
        stop_reason=run.stop_reason,
        error=error,
        text="".join(text),
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        cost_micro_usd=run.cost_micro_usd,
        usage_estimated=run.usage_estimated,
        consent_required=consent,
    )
    return JSONResponse(result.model_dump(mode="json"))


@router.get("/v1/runs/{run_id}", responses=_errors)
async def get_run(
    run_id: Annotated[str, Path(pattern=RUN_ID_PATTERN)], tenant: RunReader, request: Request
) -> RunResponse:
    run = await anyio.to_thread.run_sync(_runs(request).get, tenant, run_id)
    return RunResponse.of(run)
