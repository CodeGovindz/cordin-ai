"""Built-in tools (Task 11): spec rules, rules names, compiled requests, role grants and
the Code Interpreter cost estimate."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

from cordin.domain.agents import AgentSpec
from cordin.domain.builtins import BuiltinTool, ToolRules, builtin_selectors
from cordin.domain.compiler import (
    HarnessContext,
    create_request,
    managed_code_interpreter_arn,
    role_policy,
    update_request,
)
from cordin.domain.lifecycle import spec_hash
from cordin.domain.runtime import code_interpreter_call_micro_usd, code_interpreter_cost_micro_usd
from tests.support.agents import spec_payload

HOOK_HANDLER = Path(__file__).resolve().parents[3] / "infra" / "lambda" / "tool_hook" / "handler.py"
HOOK_ARN = "arn:aws:lambda:us-east-1:000000000000:function:cordin-dev-tool-hook"
ALL = [BuiltinTool.TODO_WRITE, BuiltinTool.RETRIEVE_CONTEXT, BuiltinTool.CODE_INTERPRETER]


def spec(**changes: Any) -> AgentSpec:
    return AgentSpec.model_validate({**spec_payload(), **changes})


def ctx(hook: str | None = HOOK_ARN) -> HarnessContext:
    return HarnessContext(
        harness_name="cordin_dev_0123456789abcdef01234567",
        role_arn="arn:aws:iam::000000000000:role/r",
        discovery_url="https://issuer/.well-known/openid-configuration",
        allowed_clients=("bff",),
        tool_hook_arn=hook,
    )


def hook_module() -> ModuleType:
    module_spec = importlib.util.spec_from_file_location("tool_hook_handler", HOOK_HANDLER)
    assert module_spec is not None
    assert module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------- spec


def test_specs_without_built_ins_keep_their_hash_and_shape() -> None:
    """Versions from before Task 11 must hash the same (ADR-0005 pins)."""
    plain = spec()
    assert "builtin_tools" not in plain.model_dump(mode="json")
    assert spec_hash(plain) == spec_hash(spec(builtin_tools=[]))


def test_built_ins_are_sorted_and_part_of_the_hash() -> None:
    a = spec(builtin_tools=["code_interpreter", "todo_write"])
    assert a.builtin_tools == [BuiltinTool.CODE_INTERPRETER, BuiltinTool.TODO_WRITE]
    assert spec_hash(a) == spec_hash(spec(builtin_tools=["todo_write", "code_interpreter"]))
    assert spec_hash(a) != spec_hash(spec())


@pytest.mark.parametrize(
    "tools",
    [
        ["shell"],
        ["read"],
        ["web_fetch"],  # web connectors instead (Task 11 F76)
        ["subagent"],
        ["browser"],
        ["@builtin"],
        ["*"],
        ["todo_write", "todo_write"],
    ],
)
def test_only_offered_built_ins_are_accepted(tools: list[str]) -> None:
    with pytest.raises(ValidationError):
        spec(builtin_tools=tools)


# ----------------------------------------------------------------- rules


def test_rules_names_are_content_hashes_within_the_hook_name_limit() -> None:
    rules = ToolRules.of([BuiltinTool.CODE_INTERPRETER, BuiltinTool.TODO_WRITE])
    assert rules == ToolRules.of([BuiltinTool.TODO_WRITE, BuiltinTool.CODE_INTERPRETER])
    assert rules.builtins == ("todo_write",)
    assert rules.code_interpreter is True
    assert len(rules.name) <= 64
    assert rules.name.startswith("cordin_")
    assert rules.name != ToolRules.of([BuiltinTool.TODO_WRITE]).name


def test_the_hook_computes_the_same_names_from_the_stored_rules() -> None:
    """The infra Lambda recomputes the name to detect tampering; both sides must agree."""
    handler = hook_module()
    for chosen in ([BuiltinTool.TODO_WRITE], ALL, [BuiltinTool.CODE_INTERPRETER]):
        rules = ToolRules.of(chosen)
        assert handler.rules_name(rules.canonical()) == rules.name
        parsed = handler.Rules(rules.canonical())
        assert parsed.builtins == frozenset(rules.builtins)
        assert parsed.code_interpreter is rules.code_interpreter


def test_selectors_are_exact_names_never_wildcards() -> None:
    assert builtin_selectors(ALL) == ["@code_interpreter", "retrieve_context", "todo_write"]
    assert builtin_selectors([]) == []


# ----------------------------------------------------------------- compiled requests


def test_a_version_with_built_ins_gets_its_tools_selectors_and_hook() -> None:
    request = create_request(spec(builtin_tools=[t.value for t in ALL]), ctx())
    assert request["allowedTools"] == ["@code_interpreter", "retrieve_context", "todo_write"]
    assert request["tools"] == [
        {
            "type": "agentcore_code_interpreter",
            "name": "code_interpreter",
            "config": {"agentCoreCodeInterpreter": {}},
        }
    ]
    [hook] = request["hooks"]
    target = hook["beforeToolCall"]["target"]["lambda"]
    assert hook["beforeToolCall"]["name"] == ToolRules.of(ALL).name
    assert target == {"arn": HOOK_ARN, "timeoutSeconds": 10, "failureMode": "deny"}


def test_without_code_interpreter_there_is_no_interpreter_tool() -> None:
    request = create_request(spec(builtin_tools=["todo_write"]), ctx())
    assert request["tools"] == []
    assert request["allowedTools"] == ["todo_write"]


def test_every_update_sends_hooks_so_an_old_hook_never_lingers() -> None:
    """UpdateHarness replaces what it is given; a version without built-ins sends []."""
    assert update_request(spec(), "h-1", ctx())["hooks"] == []
    assert create_request(spec(), ctx())["hooks"] == []
    assert create_request(spec(), ctx())["allowedTools"] == []


def test_built_ins_without_a_hook_cannot_be_compiled() -> None:
    with pytest.raises(ValueError, match="tool hook"):
        create_request(spec(builtin_tools=["todo_write"]), ctx(hook=None))


# ----------------------------------------------------------------- role grants


def statements(policy: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["Sid"]: s for s in policy["Statement"]}


def test_role_grants_for_built_ins_only_when_asked() -> None:
    plain = statements(
        role_policy(region="us-east-1", account="000000000000", model_ids=["m"], harness_name="h")
    )
    assert "ToolHook" not in plain
    assert "ManagedCodeInterpreter" not in plain
    full = statements(
        role_policy(
            region="us-east-1",
            account="000000000000",
            model_ids=["m"],
            harness_name="h",
            tool_hook_arn=HOOK_ARN,
            code_interpreter=True,
        )
    )
    assert full["ToolHook"]["Resource"] == HOOK_ARN
    assert full["ManagedCodeInterpreter"]["Resource"] == managed_code_interpreter_arn("us-east-1")
    assert ":aws:code-interpreter/aws.codeinterpreter.v1" in json.dumps(full)


# ----------------------------------------------------------------- cost


def test_a_code_interpreter_call_is_charged_a_conservative_estimate() -> None:
    """2 vCPU for 60 s and 4 GB for 960 s at the Price List rates of 2026-12-24."""
    expected = (2 * 60 * 0.0895 + 4 * 960 * 0.00945) / 3600 * 1_000_000
    assert code_interpreter_call_micro_usd() == pytest.approx(expected, abs=1)
    assert code_interpreter_cost_micro_usd(3) == 3 * code_interpreter_call_micro_usd()
    assert code_interpreter_cost_micro_usd(0) == 0
