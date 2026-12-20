"""Agent definitions: what a user builds, independent of where it runs.

`AgentSpec` is the editable draft. AgentCore configuration is generated from it at publish
time (Task 9), so nothing here mentions harnesses, runtimes or Strands.

Tool and knowledge references are added with Tasks 10 and 12, once there are connectors
and knowledge bases to reference and validate. Adding optional fields later does not
break stored specs; `schema_version` exists for changes that would.
"""

import re
import secrets
from datetime import datetime
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cordin.domain.connectors import CONNECTOR_ID_PATTERN, OPERATION_ID_PATTERN
from cordin.domain.models import ModelRef, ModelStatus, find_capability, supported_models

SPEC_SCHEMA_VERSION: Final = 1

AGENT_ID_PATTERN: Final = r"^agt_[0-9a-f]{32}$"
_AGENT_ID_RE: Final = re.compile(AGENT_ID_PATTERN)


def new_agent_id() -> str:
    return f"agt_{secrets.token_hex(16)}"


def is_agent_id(value: str) -> bool:
    return _AGENT_ID_RE.fullmatch(value) is not None


class AgentLimits(BaseModel):
    """Per-run guardrails. Always sent to the runtime explicitly, never left to defaults."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_iterations: int = Field(default=10, ge=1, le=25)
    max_tokens_per_run: int = Field(default=20_000, ge=1_000, le=100_000)
    timeout_seconds: int = Field(default=300, ge=10, le=900)


class ToolRef(BaseModel):
    """Operations of a workspace connector the agent may call (Task 10). Which revision
    of the connector is decided when a version is created, and pinned there."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connector_id: str = Field(pattern=CONNECTOR_ID_PATTERN)
    operations: list[Annotated[str, Field(pattern=OPERATION_ID_PATTERN, max_length=40)]] = Field(
        min_length=1, max_length=20
    )

    @field_validator("operations")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("operations must be unique")
        return value


class AgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    instructions: str = Field(min_length=1, max_length=20_000)
    model: ModelRef
    limits: AgentLimits = Field(default_factory=AgentLimits)
    # Tools run only in published versions; test chat on a draft runs without them
    # (Task 10 decision 2).
    tools: list[ToolRef] = Field(default_factory=list, max_length=5)

    @field_validator("tools")
    @classmethod
    def _one_ref_per_connector(cls, value: list[ToolRef]) -> list[ToolRef]:
        ids = [t.connector_id for t in value]
        if len(set(ids)) != len(ids):
            raise ValueError("list each connector once")
        return value

    @field_validator("name")
    @classmethod
    def _name_has_no_control_chars(cls, value: str) -> str:
        if any(ord(ch) < 32 for ch in value):
            raise ValueError("must not contain control characters")
        return value

    @model_validator(mode="after")
    def _model_is_supported(self) -> Self:
        cap = find_capability(self.model.provider, self.model.model_id)
        if cap is None or cap.status is not ModelStatus.SUPPORTED:
            allowed = ", ".join(supported_models())
            raise ValueError(
                f"model {self.model.provider}:{self.model.model_id} is not supported; "
                f"choose one of: {allowed}"
            )
        if self.model.inference.max_tokens > self.limits.max_tokens_per_run:
            raise ValueError("model.inference.max_tokens cannot exceed limits.max_tokens_per_run")
        return self


class Agent(BaseModel):
    """A stored agent draft. `revision` increases by one on every successful update."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=AGENT_ID_PATTERN)
    tenant_id: str
    spec: AgentSpec
    revision: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime
