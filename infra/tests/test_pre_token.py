"""The pre token generation trigger (Task 15)."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HANDLER = Path(__file__).resolve().parents[1] / "lambda" / "pre_token" / "handler.py"
WORKSPACE = "ws-" + "0a" * 12


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pre_token_handler", HANDLER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def response(metadata: Any) -> Any:
    event: dict[str, Any] = {"request": {"clientMetadata": metadata}, "response": {}}
    return load().lambda_handler(event, None)["response"]


def test_the_workspace_named_by_the_backend_becomes_a_claim() -> None:
    assert response({"cordin_workspace": WORKSPACE}) == {
        "claimsAndScopeOverrideDetails": {
            "accessTokenGeneration": {"claimsToAddOrOverride": {"cordin_workspace": WORKSPACE}}
        }
    }


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"cordin_workspace": ""},
        {"cordin_workspace": "ws-*"},
        {"cordin_workspace": WORKSPACE + "x"},
        {"cordin_workspace": [WORKSPACE]},
        {"other": WORKSPACE},
    ],
)
def test_anything_else_adds_nothing_and_never_fails(metadata: Any) -> None:
    assert response(metadata) == {}


def test_an_event_without_a_request_is_left_alone() -> None:
    assert load().lambda_handler({}, None) == {}
