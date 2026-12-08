"""Builders for valid agent specs."""

from typing import Any

from cordin.domain.agents import AgentSpec

SUPPORTED_MODEL = {"provider": "bedrock", "model_id": "us.amazon.nova-2-lite-v1:0"}


def spec_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "Support triage",
        "description": "Routes incoming tickets.",
        "instructions": "Classify the ticket and suggest a team.",
        "model": dict(SUPPORTED_MODEL),
    }
    payload.update(overrides)
    return payload


def make_spec(**overrides: Any) -> AgentSpec:
    return AgentSpec.model_validate(spec_payload(**overrides))
