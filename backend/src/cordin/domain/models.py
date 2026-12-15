"""Model references and the tested capability registry.

`ModelRef` uses our own provider names; a serializer (Task 9) maps them to AgentCore's
harness fields (bedrock -> bedrockModelConfig, openai -> openAiModelConfig, ...). There
is no free-form parameter bag: AWS documents that pass-through `additionalParams` can
redirect requests or inject headers, so only typed, bounded parameters exist.

The registry lists only models we have exercised through the harness. Capabilities come
from test results (R1, docs/research/r1/measurements.jsonl), not vendor claims.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

ModelProvider = Literal["bedrock", "openai", "gemini", "litellm"]

# Our per-call output cap. A product limit for cost control, not the model's maximum.
MAX_OUTPUT_TOKENS: Final = 4096


class ModelStatus(StrEnum):
    SUPPORTED = "supported"  # may be chosen for agents
    HEALTH_CHECK_ONLY = "health_check_only"  # reachable, but failed agent quality checks


@dataclass(frozen=True, slots=True)
class ModelCapability:
    provider: ModelProvider
    model_id: str
    status: ModelStatus
    tool_calling: bool
    parallel_tool_calls: bool
    streaming: bool
    # False means "asking for JSON in the prompt was not reliable". Structured output
    # needs schema validation or a forced tool call, never prompt text alone.
    json_by_prompt: bool
    verified_on: date
    notes: str
    # On-demand USD per million tokens for this exact ID (inference profiles are priced
    # per profile type), read from the AWS Price List API on `price_checked_on`. Used to
    # estimate run cost for budgets (ADR-0006); the AWS bill stays authoritative.
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal
    price_checked_on: date

    # USD per million tokens equals micro-USD per token, so no scaling is needed below.
    def cost_micro_usd(self, input_tokens: int, output_tokens: int) -> int:
        """Estimated cost in millionths of a dollar, rounded up to a whole micro-dollar."""
        micro = input_tokens * self.input_usd_per_mtok + output_tokens * self.output_usd_per_mtok
        return int(micro.to_integral_value(rounding=ROUND_CEILING))

    def worst_case_micro_usd(self, total_tokens: int) -> int:
        """Cost if every token of a run's budget were billed at the higher rate."""
        rate = max(self.input_usd_per_mtok, self.output_usd_per_mtok)
        return int((total_tokens * rate).to_integral_value(rounding=ROUND_CEILING))


REGISTRY: Final[tuple[ModelCapability, ...]] = (
    ModelCapability(
        provider="bedrock",
        model_id="us.amazon.nova-2-lite-v1:0",
        status=ModelStatus.SUPPORTED,
        tool_calling=True,
        parallel_tool_calls=True,
        streaming=True,
        json_by_prompt=False,
        verified_on=date(2026, 12, 8),
        notes="R1: clean answers; two tool calls in one step; JSON wrapped in code fences.",
        # USE1-Nova2.0Lite-input-tokens / -output-tokens (the `us.` profile).
        input_usd_per_mtok=Decimal("0.33"),
        output_usd_per_mtok=Decimal("2.75"),
        price_checked_on=date(2026, 12, 15),
    ),
    ModelCapability(
        provider="bedrock",
        model_id="us.amazon.nova-micro-v1:0",
        status=ModelStatus.HEALTH_CHECK_ONLY,
        tool_calling=True,
        parallel_tool_calls=True,
        streaming=True,
        json_by_prompt=False,
        verified_on=date(2026, 12, 8),
        notes=(
            "R1: leaked <thinking>/<response> tags into answers, refused plain questions "
            "when a tool was present, and denied having conversation history."
        ),
        # USE1-NovaMicro-input-tokens / -output-tokens.
        input_usd_per_mtok=Decimal("0.035"),
        output_usd_per_mtok=Decimal("0.14"),
        price_checked_on=date(2026, 12, 15),
    ),
)


def find_capability(provider: str, model_id: str) -> ModelCapability | None:
    for cap in REGISTRY:
        if cap.provider == provider and cap.model_id == model_id:
            return cap
    return None


def supported_models() -> list[str]:
    return [f"{c.provider}:{c.model_id}" for c in REGISTRY if c.status is ModelStatus.SUPPORTED]


class InferenceParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    temperature: float | None = Field(default=None, ge=0, le=1)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int = Field(default=1024, ge=1, le=MAX_OUTPUT_TOKENS)


class ModelRef(BaseModel):
    """Which model an agent uses. Validated against the registry by AgentSpec."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: ModelProvider
    model_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:/-]+$")
    inference: InferenceParams = Field(default_factory=InferenceParams)
