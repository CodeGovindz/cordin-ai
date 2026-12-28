"""Run records: one per agent execution, kept for history, metering and debugging.

Task 7 adds the deployment manifest link (which published version and pinned
dependencies ran). Test-chat runs record the draft revision they ran.
"""

import re
import secrets
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

RUN_ID_PATTERN: Final = r"^run_[0-9a-f]{32}$"
_RUN_ID_RE: Final = re.compile(RUN_ID_PATTERN)
# Run records are deleted by DynamoDB TTL this long after they start (ADR-0005).
RUN_RETENTION: Final = timedelta(days=90)


def new_run_id() -> str:
    return f"run_{secrets.token_hex(16)}"


def is_run_id(value: str) -> bool:
    return _RUN_ID_RE.fullmatch(value) is not None


class StopReason(StrEnum):
    END_TURN = "end_turn"  # the agent finished normally
    MAX_TOKENS = "max_tokens"  # one model response hit its output cap
    MAX_ITERATIONS = "max_iterations"  # AgentLimits.max_iterations reached
    TOKEN_BUDGET = "token_budget"  # noqa: S105 - not a secret; max_tokens_per_run reached
    TIMEOUT = "timeout"  # AgentLimits.timeout_seconds reached
    CANCELLED = "cancelled"  # client went away or the run was cancelled
    CONTENT_FILTERED = "content_filtered"
    TOOL_HANDOFF = "tool_handoff"  # paused for a client-side (inline) tool result
    OTHER = "other"  # engine-specific reason we have not mapped; raw value is logged


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"  # ended with `done` (any stop reason, including limits)
    FAILED = "failed"  # ended with `error`
    CANCELLED = "cancelled"  # the client disconnected before the end


class RunKind(StrEnum):
    TEST_CHAT = "test_chat"  # the draft, by a builder
    INVOKE = "invoke"  # the live deployment, by a member or an API key
    DEPLOYMENT_TEST = "deployment_test"  # a candidate awaiting approval, by a builder
    EVALUATION = "evaluation"  # a test case run by the publish gate (Task 14)


class Run(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=RUN_ID_PATTERN)
    tenant_id: str
    agent_id: str
    agent_revision: int
    kind: RunKind
    runner: str
    status: RunStatus
    started_at: datetime
    # Cognito sub, or `apikey:<key_id>`; None only for records from before Task 6.
    started_by: str | None = None
    # For invoke runs: which deployment (and so which manifest) and version ran.
    deployment_id: str | None = None
    version: int | None = None
    ended_at: datetime | None = None
    stop_reason: StopReason | None = None
    error_code: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    # Estimated cost charged to budgets (ADR-0006). `usage_estimated` means the run ended
    # without reporting its usage (for example the client disconnected mid-response), so
    # it was charged its full reservation and the token counts are a lower bound.
    cost_micro_usd: int = 0
    usage_estimated: bool = False
