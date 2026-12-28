"""Versions, deployments, approval and rollback (ADR-0005).

    POST /v1/agents/{id}/versions                         builder+  snapshot the draft (If-Match)
    GET  /v1/agents/{id}/versions                         viewer+
    GET  /v1/agents/{id}/versions/{n}                     viewer+
    GET  /v1/agents/{id}/test-cases                       viewer+   the draft's (Task 14)
    PUT  /v1/agents/{id}/test-cases           {cases}     builder+  replace them
    POST /v1/agents/{id}/deployments          {version}   builder+  publish (202)
    GET  /v1/agents/{id}/deployments                      viewer+   with live/previous/candidate
    GET  /v1/agents/{id}/deployments/{dep}                viewer+
    POST /v1/agents/{id}/deployments/{dep}/approve        owner
    POST /v1/agents/{id}/deployments/{dep}/reject         owner
    POST /v1/agents/{id}/deployments/{dep}/override       owner     {reason}, failed cases
    GET  /v1/agents/{id}/deployments/{dep}/report         viewer+   cases, approval, runs
    POST /v1/agents/{id}/rollback                         builder+  live <-> previous
    GET  /v1/agents/{id}/drift                            viewer+   AWS vs manifests (Task 10)

Publishing returns 202: until Task 9 the build finishes within the request, so the
response already shows `awaiting_approval` or `live`; with the AgentCore builder it will
show `building` and the client polls the deployment.
"""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Final

import anyio
from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cordin.api.agents import AgentId, expected_revision
from cordin.api.security import WorkspaceAccess, header_workspace
from cordin.core.errors import ErrorResponse
from cordin.domain.agents import AgentSpec
from cordin.domain.drift import DriftClass
from cordin.domain.evaluation import MAX_CASES, EvalCase, Evaluation, Score, unique_names
from cordin.domain.lifecycle import (
    DEPLOYMENT_ID_PATTERN,
    MAX_VERSION,
    AgentVersion,
    Deployment,
    DeploymentState,
    Manifest,
    PinnedTool,
    Pointer,
    VersionStatus,
)
from cordin.domain.workspaces import Permission
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.services.publishing import PublishingService, Report

router = APIRouter(prefix="/v1/agents", tags=["publishing"])

Reader = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_READ))]
Publisher = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_PUBLISH))]
Approver = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_APPROVE))]
Writer = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_WRITE))]
RollbackActor = Annotated[WorkspaceAccess, Depends(header_workspace(Permission.AGENT_ROLLBACK))]
VersionNumber = Annotated[int, Path(ge=1, le=MAX_VERSION)]
DeploymentId = Annotated[str, Path(pattern=DEPLOYMENT_ID_PATTERN)]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (401, 403, 404, 409)
}


class VersionResponse(BaseModel):
    number: int
    spec: AgentSpec
    spec_hash: str
    draft_revision: int
    status: VersionStatus
    tools: list[PinnedTool] = Field(description="Connector revisions this version pinned")
    cases: list[EvalCase] = Field(description="Test cases run before it may go live")
    created_by: str
    created_at: datetime

    @classmethod
    def of(cls, v: AgentVersion) -> "VersionResponse":
        return cls.model_validate(v.model_dump(exclude={"tenant_id", "agent_id"}))


class VersionList(BaseModel):
    items: list[VersionResponse]
    next_before: int | None = Field(description="Pass as `before` for the next page.")


# ARNs name Cordin's AWS account and resources; workspaces never see them (Task 10d).
_ARN_FIELDS: Final = frozenset(n for n in Manifest.model_fields if n.endswith("_arn"))


class ManifestView(BaseModel):
    """A deployment's manifest as members see it: everything but the AWS ARNs."""

    builder: str
    version: int
    draft_revision: int
    spec_hash: str
    model_provider: str
    model_id: str
    model_price_checked_on: str
    harness_id: str | None
    harness_version: str | None
    endpoint: str | None
    request_sha256: str | None
    model_lifecycle: str | None
    tool_policy_id: str | None
    tool_policy_sha256: str | None


class DeploymentResponse(BaseModel):
    id: str
    version: int
    state: DeploymentState
    publisher: str
    created_at: datetime
    built_at: datetime | None
    manifest: ManifestView | None
    approver: str | None
    self_approved: bool
    decided_at: datetime | None
    reason: str | None

    @classmethod
    def of(cls, d: Deployment) -> "DeploymentResponse":
        body = d.model_dump(exclude={"tenant_id", "agent_id", "manifest"})
        manifest = d.manifest.model_dump(exclude=set(_ARN_FIELDS)) if d.manifest else None
        return cls.model_validate({**body, "manifest": manifest})


class DeploymentList(BaseModel):
    live: str | None
    previous: str | None
    candidate: str | None
    items: list[DeploymentResponse]


class PointerResponse(BaseModel):
    live: str | None
    previous: str | None
    candidate: str | None

    @classmethod
    def of(cls, p: Pointer) -> "PointerResponse":
        return cls(live=p.live, previous=p.previous, candidate=p.candidate)


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, le=MAX_VERSION)


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str | None = Field(default=None, max_length=500)


class TestCases(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cases: list[EvalCase] = Field(max_length=MAX_CASES)

    @field_validator("cases")
    @classmethod
    def _unique(cls, cases: list[EvalCase]) -> list[EvalCase]:
        unique_names(cases)
        return cases


class OverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=500)


class CaseView(BaseModel):
    name: str
    passed: bool
    failures: list[str]
    reply: str
    tools: list[str]
    run_id: str | None
    cost_micro_usd: int
    expect: str | None
    score: Score | None = Field(description="Information only: it decides nothing")


class EvaluationView(BaseModel):
    passed: bool
    cases: list[CaseView]
    started_at: datetime
    finished_at: datetime
    overridden_by: str | None
    override_reason: str | None
    overridden_at: datetime | None

    @classmethod
    def of(cls, e: Evaluation) -> "EvaluationView":
        return cls.model_validate(
            e.model_dump(
                exclude={
                    "deployment_id": True,
                    "version": True,
                    "cases": {"__all__": {"session_id"}},
                }
            )
        )


class RunTotals(BaseModel):
    count: int
    failed: int
    cost_micro_usd: int


class ReportResponse(BaseModel):
    deployment: DeploymentResponse
    evaluation: EvaluationView | None = Field(description="None without test cases")
    scores_pending: bool
    runs: RunTotals = Field(description="Invocations of this deployment")

    @classmethod
    def of(cls, r: Report) -> "ReportResponse":
        return cls(
            deployment=DeploymentResponse.of(r.deployment),
            evaluation=EvaluationView.of(r.evaluation) if r.evaluation else None,
            scores_pending=r.scoring,
            runs=RunTotals(count=r.runs, failed=r.failed_runs, cost_micro_usd=r.cost_micro_usd),
        )


def _service(request: Request) -> PublishingService:
    service: PublishingService = request.app.state.publishing
    return service


def _lifecycle(request: Request) -> LifecycleRepository:
    repo: LifecycleRepository = request.app.state.lifecycle
    return repo


async def _known_agent(request: Request, tenant: str, agent_id: str) -> None:
    """404 for an agent that does not exist in this workspace, before any other lookup."""
    await anyio.to_thread.run_sync(request.app.state.agent_repository.get, tenant, agent_id)


# ----------------------------------------------------------------- versions


@router.post(
    "/{agent_id}/versions",
    status_code=HTTPStatus.CREATED,
    responses={**_errors, 412: {"model": ErrorResponse}, 428: {"model": ErrorResponse}},
)
async def create_version(
    agent_id: AgentId,
    access: Publisher,
    request: Request,
    response: Response,
    if_match: Annotated[str | None, Header(max_length=40)] = None,
) -> VersionResponse:
    revision = expected_revision(if_match)
    version = await anyio.to_thread.run_sync(
        lambda: _service(request).create_version(
            access.workspace_id,
            agent_id,
            expected_revision=revision,
            actor=access.session.user_sub,
        )
    )
    response.headers["Location"] = f"/v1/agents/{agent_id}/versions/{version.number}"
    return VersionResponse.of(version)


@router.get("/{agent_id}/versions", responses=_errors)
async def list_versions(
    agent_id: AgentId,
    access: Reader,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[int | None, Query(ge=2, le=MAX_VERSION)] = None,
) -> VersionList:
    await _known_agent(request, access.workspace_id, agent_id)
    items = await anyio.to_thread.run_sync(
        lambda: _lifecycle(request).versions(
            access.workspace_id, agent_id, limit=limit, before=before
        )
    )
    next_before = items[-1].number if len(items) == limit and items[-1].number > 1 else None
    return VersionList(items=[VersionResponse.of(v) for v in items], next_before=next_before)


@router.get("/{agent_id}/versions/{number}", responses=_errors)
async def get_version(
    agent_id: AgentId, number: VersionNumber, access: Reader, request: Request
) -> VersionResponse:
    await _known_agent(request, access.workspace_id, agent_id)
    version = await anyio.to_thread.run_sync(
        _lifecycle(request).version, access.workspace_id, agent_id, number
    )
    return VersionResponse.of(version)


# ----------------------------------------------------------------- test cases


@router.get("/{agent_id}/test-cases", responses=_errors)
async def get_test_cases(agent_id: AgentId, access: Reader, request: Request) -> TestCases:
    cases = await anyio.to_thread.run_sync(_service(request).cases, access.workspace_id, agent_id)
    return TestCases(cases=cases)


@router.put("/{agent_id}/test-cases", responses=_errors)
async def put_test_cases(
    agent_id: AgentId, body: TestCases, access: Writer, request: Request
) -> TestCases:
    """Replace the draft's test cases. They run for versions created from now on, with
    the agent's real tools: a case that triggers a write operation writes."""
    cases = await anyio.to_thread.run_sync(
        lambda: _service(request).put_cases(
            access.workspace_id, agent_id, body.cases, actor=access.session.user_sub
        )
    )
    return TestCases(cases=cases)


# ----------------------------------------------------------------- deployments


@router.post("/{agent_id}/deployments", status_code=HTTPStatus.ACCEPTED, responses=_errors)
async def publish(
    agent_id: AgentId,
    body: PublishRequest,
    access: Publisher,
    request: Request,
    response: Response,
) -> DeploymentResponse:
    await _known_agent(request, access.workspace_id, agent_id)
    deployment = await anyio.to_thread.run_sync(
        lambda: _service(request).publish(
            access.workspace_id, agent_id, body.version, actor=access.session.user_sub
        )
    )
    response.headers["Location"] = f"/v1/agents/{agent_id}/deployments/{deployment.id}"
    return DeploymentResponse.of(deployment)


@router.get("/{agent_id}/deployments", responses=_errors)
async def list_deployments(agent_id: AgentId, access: Reader, request: Request) -> DeploymentList:
    await _known_agent(request, access.workspace_id, agent_id)
    repo = _lifecycle(request)
    pointer = await anyio.to_thread.run_sync(repo.pointer, access.workspace_id, agent_id)
    items = await anyio.to_thread.run_sync(repo.deployments, access.workspace_id, agent_id)
    return DeploymentList(
        live=pointer.live,
        previous=pointer.previous,
        candidate=pointer.candidate,
        items=[DeploymentResponse.of(d) for d in items],
    )


@router.get("/{agent_id}/deployments/{deployment_id}", responses=_errors)
async def get_deployment(
    agent_id: AgentId, deployment_id: DeploymentId, access: Reader, request: Request
) -> DeploymentResponse:
    await _known_agent(request, access.workspace_id, agent_id)
    deployment = await anyio.to_thread.run_sync(
        _lifecycle(request).deployment, access.workspace_id, agent_id, deployment_id
    )
    return DeploymentResponse.of(deployment)


@router.post("/{agent_id}/deployments/{deployment_id}/approve", responses=_errors)
async def approve(
    agent_id: AgentId, deployment_id: DeploymentId, access: Approver, request: Request
) -> DeploymentResponse:
    await _known_agent(request, access.workspace_id, agent_id)
    deployment = await anyio.to_thread.run_sync(
        lambda: _service(request).approve(
            access.workspace_id, agent_id, deployment_id, actor=access.session.user_sub
        )
    )
    return DeploymentResponse.of(deployment)


@router.post("/{agent_id}/deployments/{deployment_id}/reject", responses=_errors)
async def reject(
    agent_id: AgentId,
    deployment_id: DeploymentId,
    body: RejectRequest,
    access: Approver,
    request: Request,
) -> DeploymentResponse:
    await _known_agent(request, access.workspace_id, agent_id)
    deployment = await anyio.to_thread.run_sync(
        lambda: _service(request).reject(
            access.workspace_id,
            agent_id,
            deployment_id,
            actor=access.session.user_sub,
            reason=body.reason or None,
        )
    )
    return DeploymentResponse.of(deployment)


@router.post("/{agent_id}/deployments/{deployment_id}/override", responses=_errors)
async def override(
    agent_id: AgentId,
    deployment_id: DeploymentId,
    body: OverrideRequest,
    access: Approver,
    request: Request,
) -> DeploymentResponse:
    """Let a version that failed its test cases go on, with the reason audited."""
    await _known_agent(request, access.workspace_id, agent_id)
    deployment = await anyio.to_thread.run_sync(
        lambda: _service(request).override(
            access.workspace_id,
            agent_id,
            deployment_id,
            actor=access.session.user_sub,
            reason=body.reason,
        )
    )
    return DeploymentResponse.of(deployment)


@router.get("/{agent_id}/deployments/{deployment_id}/report", responses=_errors)
async def report(
    agent_id: AgentId, deployment_id: DeploymentId, access: Reader, request: Request
) -> ReportResponse:
    found = await anyio.to_thread.run_sync(
        _service(request).report, access.workspace_id, agent_id, deployment_id
    )
    return ReportResponse.of(found)


class DriftView(BaseModel):
    drift_class: DriftClass
    blocking: bool
    deployment_id: str
    resource: str
    expected: str
    actual: str


class DriftReport(BaseModel):
    drifted: bool = Field(description="True if anything blocks publishing (D1)")
    findings: list[DriftView]


@router.get("/{agent_id}/drift", responses=_errors)
async def drift(agent_id: AgentId, access: Reader, request: Request) -> DriftReport:
    """Compare the live, previous and candidate deployments with AWS (ADR-0005). Every
    publish runs the same check and is refused while anything blocking is found."""
    findings = await anyio.to_thread.run_sync(
        _service(request).drift, access.workspace_id, agent_id
    )
    return DriftReport(
        drifted=any(f.blocking for f in findings),
        findings=[
            DriftView(**f.model_dump(exclude={"fixed_by_publishing"}), blocking=f.blocking)
            for f in findings
        ],
    )


@router.post("/{agent_id}/rollback", responses=_errors)
async def rollback(agent_id: AgentId, access: RollbackActor, request: Request) -> PointerResponse:
    pointer = await anyio.to_thread.run_sync(
        lambda: _service(request).rollback(
            access.workspace_id, agent_id, actor=access.session.user_sub
        )
    )
    return PointerResponse.of(pointer)
