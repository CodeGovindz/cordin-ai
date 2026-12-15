"""Agent versions, deployments and the routing pointer (ADR-0005, ADR-0002).

- An **AgentVersion** is an immutable, numbered snapshot of a draft.
- A **Deployment** is one build of one version, with its manifest. It moves
  `building` → `awaiting_approval` → `live` → `previous` → `retired`, or ends in
  `build_failed` or `rejected`.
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
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from cordin.domain.agents import AgentSpec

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
    AWAITING_APPROVAL = "awaiting_approval"
    LIVE = "live"
    PREVIOUS = "previous"
    RETIRED = "retired"
    BUILD_FAILED = "build_failed"
    REJECTED = "rejected"


IN_PROGRESS: Final = frozenset({DeploymentState.BUILDING, DeploymentState.AWAITING_APPROVAL})


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
    harness_version: str | None = None
    endpoint: str | None = None
    request_sha256: str | None = None
    model_lifecycle: str | None = None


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


class Pointer(_Frozen):
    live: str | None = None
    previous: str | None = None
    candidate: str | None = None
    generation: int = 0
    last_version: int = 0
