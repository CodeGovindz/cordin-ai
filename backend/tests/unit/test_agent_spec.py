from typing import Any

import pytest
from pydantic import ValidationError

from cordin.domain.agents import AgentSpec, is_agent_id, new_agent_id
from cordin.domain.models import MAX_OUTPUT_TOKENS, REGISTRY, ModelStatus
from tests.support.agents import SUPPORTED_MODEL, make_spec, spec_payload


def test_defaults_are_explicit_and_bounded() -> None:
    spec = make_spec()

    assert spec.limits.max_iterations == 10
    assert spec.limits.max_tokens_per_run == 20_000
    assert spec.limits.timeout_seconds == 300
    assert spec.model.inference.max_tokens == 1024


def test_whitespace_is_trimmed() -> None:
    assert make_spec(name="  Triage  ").name == "Triage"


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        (
            {"model": {"provider": "bedrock", "model_id": "us.amazon.nova-micro-v1:0"}},
            "not supported",
        ),
        ({"model": {"provider": "bedrock", "model_id": "made.up-model"}}, "not supported"),
        ({"model": {"provider": "openai", "model_id": "gpt-x"}}, "not supported"),
        ({"model": {"provider": "anthropic", "model_id": "claude"}}, "provider"),
        (
            {"model": {**SUPPORTED_MODEL, "additionalParams": {"apiBase": "https://evil"}}},
            "additionalParams",
        ),
        (
            {"model": {**SUPPORTED_MODEL, "inference": {"max_tokens": MAX_OUTPUT_TOKENS + 1}}},
            "max_tokens",
        ),
        ({"model": {**SUPPORTED_MODEL, "inference": {"temperature": 1.5}}}, "temperature"),
        ({"limits": {"max_iterations": 26}}, "max_iterations"),
        ({"limits": {"timeout_seconds": 5}}, "timeout_seconds"),
        (
            {
                "limits": {"max_tokens_per_run": 1000},
                "model": {**SUPPORTED_MODEL, "inference": {"max_tokens": 2000}},
            },
            "cannot exceed",
        ),
        ({"name": ""}, "name"),
        ({"name": "bad\nname"}, "control characters"),
        ({"instructions": "x" * 20_001}, "instructions"),
        ({"tools": [{"connector_id": "con_x", "operations": ["a"]}]}, "connector_id"),
        ({"tools": [{"connector_id": "con_" + "a" * 24, "operations": []}]}, "operations"),
        ({"tools": [{"connector_id": "con_" + "a" * 24, "operations": ["a__b"]}]}, "operations"),
        ({"tools": [{"connector_id": "con_" + "a" * 24, "operations": ["a", "a"]}]}, "unique"),
        (
            {"tools": [{"connector_id": "con_" + "a" * 24, "operations": ["a"]}] * 2},
            "each connector once",
        ),
        (
            {
                "tools": [
                    {"connector_id": "con_" + f"{i:024x}", "operations": ["a"]} for i in range(6)
                ]
            },
            "tools",
        ),
    ],
)
def test_invalid_specs_are_rejected(overrides: dict[str, Any], fragment: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        AgentSpec.model_validate(spec_payload(**overrides))

    assert fragment in str(excinfo.value)


def test_every_supported_model_validates() -> None:
    for cap in REGISTRY:
        payload = spec_payload(model={"provider": cap.provider, "model_id": cap.model_id})
        if cap.status is ModelStatus.SUPPORTED:
            AgentSpec.model_validate(payload)
        else:
            with pytest.raises(ValidationError):
                AgentSpec.model_validate(payload)


def test_agent_ids_are_random_and_well_formed() -> None:
    ids = {new_agent_id() for _ in range(1000)}

    assert len(ids) == 1000
    assert all(is_agent_id(i) for i in ids)
    assert not is_agent_id("agt_../../etc")
