"""Drift between what Cordin built and what AWS has now (ADR-0005 decision 5).

Only D1 (an out-of-band AWS change) blocks publishing; D3 (model lifecycle) warns.
D2 does not apply to OpenAPI connectors (their schema is a copy we keep), D4 is not
observable, and D5 dependencies do not exist yet.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class DriftClass(StrEnum):
    OUT_OF_BAND = "D1"
    MODEL_LIFECYCLE = "D3"


class DriftFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    drift_class: DriftClass
    deployment_id: str
    resource: str  # e.g. "endpoint slot_a", "target r0123456789", "policy cordin_dev_..."
    expected: str
    actual: str

    @property
    def blocking(self) -> bool:
        return self.drift_class is DriftClass.OUT_OF_BAND
