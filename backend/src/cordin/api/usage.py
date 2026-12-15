"""Usage and budgets (Task 6, ADR-0006).

    GET /v1/workspaces/{ws}/usage    member+: this month, for the workspace and for me
    PUT /v1/workspaces/{ws}/budget   owner: lower the workspace's monthly budget

Amounts are whole micro-dollars (millionths of a US dollar), estimated from model
prices; the AWS bill is authoritative. Months are calendar months in UTC.
"""

from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from cordin.api.security import WorkspaceAccess, path_workspace
from cordin.core.errors import AppError, ErrorResponse
from cordin.domain.usage import MonthlyUsage, Scope, UsageLimits, month_of
from cordin.domain.workspaces import Permission
from cordin.repositories.usage import UsageRepository
from cordin.services.test_chat import Clock

router = APIRouter(tags=["usage"])

UsageReader = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.USAGE_READ))]
SettingsManager = Annotated[WorkspaceAccess, Depends(path_workspace(Permission.WORKSPACE_SETTINGS))]

_errors: dict[int | str, dict[str, Any]] = {
    s: {"model": ErrorResponse} for s in (400, 401, 403, 404)
}


class BudgetAboveDefaultError(AppError):
    code = "budget_above_default"


class UsageView(BaseModel):
    spent_micro_usd: int
    reserved_micro_usd: int = Field(description="Held for runs in progress.")
    budget_micro_usd: int
    remaining_micro_usd: int
    active_runs: int
    runs: int
    input_tokens: int
    output_tokens: int

    @classmethod
    def of(cls, usage: MonthlyUsage) -> "UsageView":
        return cls(
            spent_micro_usd=usage.spent_micro_usd,
            reserved_micro_usd=usage.reserved_micro_usd,
            budget_micro_usd=usage.budget_micro_usd,
            remaining_micro_usd=usage.remaining_micro_usd,
            active_runs=usage.active_runs,
            runs=usage.runs,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )


class UsageResponse(BaseModel):
    month: str
    workspace: UsageView
    you: UsageView = Field(description="Your runs in every workspace this month.")


class BudgetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monthly_micro_usd: int | None = Field(
        ge=0, le=10**12, description="null restores the default budget."
    )


class BudgetResponse(BaseModel):
    monthly_micro_usd: int
    default_micro_usd: int


def _usage(request: Request) -> UsageRepository:
    repo: UsageRepository = request.app.state.usage
    return repo


def _limits(request: Request) -> UsageLimits:
    limits: UsageLimits = request.app.state.usage_limits
    return limits


def _clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


@router.get("/v1/workspaces/{workspace_id}/usage", responses=_errors)
async def get_usage(request: Request, access: UsageReader) -> UsageResponse:
    now = _clock(request)()
    month = month_of(now)
    usage = await anyio.to_thread.run_sync(
        _usage(request).month,
        access.workspace_id,
        access.session.user_sub,
        month,
        _limits(request),
        now,
    )
    return UsageResponse(
        month=month,
        workspace=UsageView.of(usage[Scope.WORKSPACE]),
        you=UsageView.of(usage[Scope.USER]),
    )


@router.put("/v1/workspaces/{workspace_id}/budget", responses=_errors)
async def set_budget(
    body: BudgetRequest, request: Request, access: SettingsManager
) -> BudgetResponse:
    limits = _limits(request)
    default = limits.workspace_monthly_micro_usd
    if body.monthly_micro_usd is not None and body.monthly_micro_usd > default:
        raise BudgetAboveDefaultError(
            f"A workspace budget can be at most the default of {default} micro-USD."
        )
    repo = _usage(request)

    def store() -> None:
        repo.set_workspace_budget(
            access.workspace_id,
            body.monthly_micro_usd,
            actor=access.session.user_sub,
            at=_clock(request)(),
        )

    await anyio.to_thread.run_sync(store)
    effective = await anyio.to_thread.run_sync(repo.workspace_budget, access.workspace_id, limits)
    return BudgetResponse(monthly_micro_usd=effective, default_micro_usd=default)
