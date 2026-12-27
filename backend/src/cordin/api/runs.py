"""Test chat and invoke (Server-Sent Events or JSON), and run lookup.

Each SSE message is `event: <type>` plus `data: <json>` with the same `type` inside, so
clients can use either EventSource listeners or a single JSON parser.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import datetime
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Path, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from cordin.api.agents import AgentId
from cordin.api.security import AgentInvoker, AgentTester, Invoker, RunReader, auth_service
from cordin.core.errors import ErrorResponse, ServiceBusyError
from cordin.domain.conversations import CONVERSATION_ID_PATTERN
from cordin.domain.lifecycle import DEPLOYMENT_ID_PATTERN
from cordin.domain.runs import RUN_ID_PATTERN, Run, RunKind, RunStatus, StopReason
from cordin.integrations.cognito import IdentityProviderError, MachineTokens
from cordin.repositories.agents import AgentNotFoundError
from cordin.repositories.runs import RunRepository
from cordin.runners.events import ConsentRequired, RunError, RunEvent, TextDelta
from cordin.services.runs import PreparedRun, RunService, TokenProvider

router = APIRouter(tags=["runs"])
logger = logging.getLogger("cordin.api.runs")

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
    return _event_stream(service, prepared, body.message)


class RuntimeAuthUnavailableError(ServiceBusyError):
    code = "runtime_auth_unavailable"

    def __init__(self) -> None:
        super().__init__("The agent cannot be reached right now. Try again shortly.")


def _token_provider(request: Request, invoker: Invoker) -> TokenProvider:
    """The bearer token a harness run sends (ADR-0008): the member's own access token,
    refreshed if needed, or the workspace machine token for API keys."""
    if invoker.session is not None:
        session = invoker.session
        auth = auth_service(request)
        return lambda: auth.fresh_access_token(session)
    machine: MachineTokens | None = request.app.state.machine_tokens

    def machine_token() -> str:
        if machine is None:
            raise RuntimeAuthUnavailableError()
        try:
            return machine.token()
        except IdentityProviderError:
            logger.warning("machine token unavailable", exc_info=True)
            raise RuntimeAuthUnavailableError() from None

    return machine_token


def _event_stream(service: RunService, prepared: PreparedRun, message: str) -> StreamingResponse:
    async def body_stream() -> AsyncIterator[bytes]:
        async for event in service.stream(prepared, message):
            yield sse(event)

    return StreamingResponse(
        body_stream(),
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
        lambda: auth_service(request).fresh_access_token(session),  # harness builds only
    )
    return _event_stream(service, prepared, body.message)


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
    prepared = await service.prepare_invoke(
        invoker.workspace_id,
        invoker.principal,
        agent_id,
        _token_provider(request, invoker),
        as_member=invoker.session is not None,
        conversation_id=body.conversation_id,
    )
    if accept is not None and "text/event-stream" in accept:
        return _event_stream(service, prepared, body.message)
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
