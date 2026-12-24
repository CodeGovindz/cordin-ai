"""Agent versions, deployments and the routing pointer (ADR-0005, ADR-0002).

- An **AgentVersion** is an immutable, numbered snapshot of a draft.
- A **Deployment** is one build of one version, with its manifest. It moves
  `building` → `awaiting_approval` → `promoting` → `live` → `previous` → `retired`, or
  ends in `build_failed` or `rejected`.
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
    AWAITING_APPROVAL = "awaiting_approval"  # built; testable on the DEFAULT endpoint
    PROMOTING = "promoting"  # approved; being built onto its endpoint slot (ADR-0009)
    LIVE = "live"
    PREVIOUS = "previous"
    RETIRED = "retired"
    BUILD_FAILED = "build_failed"
    REJECTED = "rejected"


IN_PROGRESS: Final = frozenset(
    {DeploymentState.BUILDING, DeploymentState.AWAITING_APPROVAL, DeploymentState.PROMOTING}
)
# The account allows DEFAULT plus two named endpoints per agent (R1; quota L-9B442722 is
# 3 including DEFAULT). Live and previous take one slot each; a new version is built on
# DEFAULT and, once approved, onto the slot that is not live (ADR-0009).
ENDPOINT_SLOTS: Final = ("slot_a", "slot_b")


def spare_slot(live_slot: str | None) -> str:
    return ENDPOINT_SLOTS[1] if live_slot == ENDPOINT_SLOTS[0] else ENDPOINT_SLOTS[0]


def build_job_id(deployment_id: str) -> str:
    return f"build-{deployment_id}"


def promote_job_id(deployment_id: str) -> str:
    return f"promote-{deployment_id}"


class JobKind(StrEnum):
    BUILD = "build"  # create or update the harness; then await approval
    PROMOTE = "promote"  # point the deployment's slot at its version; then go live
    CLEANUP = "cleanup"  # delete a deleted agent's harness, role and log groups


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
    endpoint: str | None = None  # the deployment's slot, set when it is promoted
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
    endpoint: str | None = None  # slot chosen at approval
    live_at: datetime | None = None


class HarnessRecord(_Frozen):
    """The agent's AWS resources, created at its first publish (one harness per agent)."""

    harness_name: str
    harness_id: str
    harness_arn: str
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


class Pointer(_Frozen):
    live: str | None = None
    previous: str | None = None
    candidate: str | None = None
    generation: int = 0
    last_version: int = 0
