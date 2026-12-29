"""Agent versions, deployments and the routing pointer (ADR-0005, ADR-0002).

- An **AgentVersion** is an immutable, numbered snapshot of a draft.
- A **Deployment** is one build of one version, with its manifest. It moves
  `building` → `evaluating` (only with test cases) → `awaiting_approval` → `promoting` →
  `live` → `previous` → `retired`, or ends in `build_failed` or `rejected`. A version
  that fails its cases stops at `evaluation_failed` until an owner overrides or rejects
  it, or a newer publish replaces it.
- The **pointer** says which deployment is `live`, `previous` and `candidate`. Every
  change to it is a conditional write on its `generation`, so two publishes or a publish
  and a rollback cannot both win.
"""

import hashlib
import json
import re
import secrets
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from cordin.domain.agents import AgentSpec
from cordin.domain.builtins import BuiltinTool
from cordin.domain.evaluation import EvalCase

DEPLOYMENT_ID_PATTERN: Final = r"^dep_[0-9a-f]{32}$"
_DEPLOYMENT_ID_RE: Final = re.compile(DEPLOYMENT_ID_PATTERN)
MAX_VERSION: Final = 999_999  # sort keys hold six digits


def new_deployment_id() -> str:
    return f"dep_{secrets.token_hex(16)}"


def is_deployment_id(value: str) -> bool:
    return _DEPLOYMENT_ID_RE.fullmatch(value) is not None


def spec_hash(spec: AgentSpec) -> str:
    """SHA-256 of the spec's canonical JSON: equal specs always hash the same."""
    canonical = json.dumps(
        spec.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class VersionStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"  # a pinned dependency was deleted (Task 10); copy into a draft


class DeploymentState(StrEnum):
    BUILDING = "building"
    EVALUATING = "evaluating"  # built; its test cases are running (Task 14)
    EVALUATION_FAILED = "evaluation_failed"  # held until overridden, rejected or replaced
    AWAITING_APPROVAL = "awaiting_approval"  # built; testable on the DEFAULT endpoint
    PROMOTING = "promoting"  # approved; being built onto its endpoint slot (ADR-0009)
    LIVE = "live"
    PREVIOUS = "previous"
    RETIRED = "retired"
    BUILD_FAILED = "build_failed"
    REJECTED = "rejected"


# Each deployment gets its own harness, never updated, and is called on the harness's
# DEFAULT endpoint, so publishing costs one AWS build and going live costs none
# (ADR-0009, amendment).
DEFAULT_ENDPOINT: Final = "DEFAULT"


def build_job_id(deployment_id: str) -> str:
    return f"build-{deployment_id}"


def promote_job_id(deployment_id: str) -> str:
    return f"promote-{deployment_id}"


def evaluate_job_id(deployment_id: str) -> str:
    return f"evaluate-{deployment_id}"


def score_job_id(deployment_id: str) -> str:
    return f"score-{deployment_id}"


class JobKind(StrEnum):
    BUILD = "build"  # create the deployment's harness; then await approval
    PROMOTE = "promote"  # check the harness is as built; then go live
    EVALUATE = "evaluate"  # run the version's test cases against the built harness
    SCORE = "score"  # add quality scores to an evaluation; decides nothing
    FORGET_MEMBER = "forget_member"  # delete a removed member's long-term memory
    CLEANUP = "cleanup"  # delete a deleted agent's harnesses, role and log groups


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PinnedTool(_Frozen):
    """A connector revision a version was built with (ADR-0005 decision 3): its gateway
    target and the operations the agent may call there.

    `gateway` is `tools` for a workspace connector (`connector_id` is its ID, `revision`
    its revision) or `user` for a catalog connector (`connector_id` is the catalog ID,
    `revision` the catalog version)."""

    gateway: Literal["tools", "user"] = "tools"
    connector_id: str
    revision: int
    target_name: str
    target_id: str
    schema_sha256: str
    operations: list[str]
    knowledge: bool = False  # a knowledge connector: each search is charged

    @property
    def actions(self) -> list[str]:
        """Gateway tool names, which are also the Cedar actions."""
        return [f"{self.target_name}___{op}" for op in self.operations]


class AgentVersion(_Frozen):
    tenant_id: str
    agent_id: str
    number: int = Field(ge=1, le=MAX_VERSION)
    spec: AgentSpec
    spec_hash: str
    draft_revision: int
    created_by: str
    created_at: datetime
    status: VersionStatus = VersionStatus.ACTIVE
    tools: list[PinnedTool] = Field(default_factory=list)
    cases: list[EvalCase] = Field(default_factory=list)  # run before it may go live

    @property
    def uses_user_tools(self) -> bool:
        """Its tools act as the member who runs it, so it needs a member's token."""
        return any(t.gateway == "user" for t in self.tools)

    @property
    def builtin_tools(self) -> frozenset[BuiltinTool]:
        return frozenset(self.spec.builtin_tools)


class Manifest(_Frozen):
    """What a deployment runs (ADR-0005 decision 4). Fields Task 9 fills from the AWS
    build stay None until then; `builder` says which builder produced the manifest."""

    builder: str
    version: int
    draft_revision: int
    spec_hash: str
    model_provider: str
    model_id: str
    model_price_checked_on: str
    harness_id: str | None = None
    harness_arn: str | None = None
    harness_version: str | None = None
    endpoint: str | None = None  # the harness endpoint to call: DEFAULT
    member_sign_in: bool = False  # called with a member's token, not AWS sign-in
    request_sha256: str | None = None
    model_lifecycle: str | None = None
    execution_role_arn: str | None = None
    # Tools (Task 10): the shared gateway and the version's Cedar policy. The pinned
    # targets are the version's `tools`.
    gateway_arn: str | None = None
    tool_policy_id: str | None = None
    tool_policy_sha256: str | None = None
    user_gateway_arn: str | None = None  # per-user tools (Task 10b)
    tool_rules_name: str | None = None  # the built-in tools hook (Task 11)


class Deployment(_Frozen):
    id: str = Field(pattern=DEPLOYMENT_ID_PATTERN)
    tenant_id: str
    agent_id: str
    version: int
    state: DeploymentState
    publisher: str
    created_at: datetime
    built_at: datetime | None = None
    manifest: Manifest | None = None
    approver: str | None = None
    self_approved: bool = False
    decided_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=500)
    live_at: datetime | None = None


class HarnessRecord(_Frozen):
    """What all of an agent's deployments share, created at its first publish: the name
    its harnesses and tool policies start from, and its execution role. Each
    deployment's own harness is in its manifest."""

    harness_name: str
    role_name: str
    role_arn: str


class Job(_Frozen):
    """Durable work for the publish worker. Written in the same transaction as the state
    change that needs it and deleted in the one that completes it, so a restart resumes
    exactly the unfinished work."""

    id: str
    kind: JobKind
    tenant_id: str
    agent_id: str
    deployment_id: str | None = None
    harness: HarnessRecord | None = None  # CLEANUP only: what to delete
    member: str | None = None  # FORGET_MEMBER only: their sub (`agent_id` is empty)
    attempts: int = 0  # times a worker has started it


class Pointer(_Frozen):
    live: str | None = None
    previous: str | None = None
    candidate: str | None = None
    generation: int = 0
    last_version: int = 0
