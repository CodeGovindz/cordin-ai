"""The built-in tools hook (Task 11): decisions per tool type, rules checked by name."""

import hashlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HANDLER = Path(__file__).resolve().parents[1] / "lambda" / "tool_hook" / "handler.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tool_hook_handler", HANDLER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tool_hook_handler"] = module
    spec.loader.exec_module(module)
    return module


handler = _load()


def canonical(builtins: list[str], code_interpreter: bool) -> str:
    """The backend's `ToolRules.canonical()` (backend/src/cordin/domain/builtins.py)."""
    body = {"builtins": sorted(builtins), "code_interpreter": code_interpreter}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def name_of(text: str) -> str:
    return f"cordin_{hashlib.sha256(text.encode()).hexdigest()[:32]}"


class FakeDynamo:
    def __init__(self, items: dict[str, str]) -> None:
        self.items = items
        self.reads: list[str] = []

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        key = kwargs["Key"]["pk"]["S"]
        self.reads.append(key)
        assert kwargs["ConsistentRead"] is True
        if key not in self.items:
            return {}
        return {"Item": {"pk": {"S": key}, "rules": {"S": self.items[key]}}}


RULES = canonical(["todo_write"], code_interpreter=True)
NAME = name_of(RULES)


def table(items: dict[str, str] | None = None) -> Any:
    return handler.RulesTable(FakeDynamo({NAME: RULES} if items is None else items), "t")


def event(
    tool_type: str, tool_name: str, name: str = NAME, kind: str = "before_tool_call"
) -> dict[str, Any]:
    return {
        "event": kind,
        "name": name,
        "harnessArn": "arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/x",
        "sessionId": "s" * 43,
        "context": {
            "toolName": tool_name,
            "toolType": tool_type,
            "toolInput": {"todos": ["x"]},
            "toolUseId": "t1",
        },
    }


# The backend's own names are checked against this handler in
# backend/tests/unit/test_builtins.py.


@pytest.mark.parametrize(
    ("tool_type", "tool_name", "decision"),
    [
        ("builtin", "todo_write", "allow"),
        ("agentcore_code_interpreter", "code_interpreter", "allow"),
        ("agentcore_gateway", "rabc___getUser", "allow"),  # Cedar decides gateway tools
        ("builtin", "shell", "deny"),
        ("builtin", "web_fetch", "deny"),
        ("builtin", "retrieve_context", "deny"),  # not in these rules
        ("agentcore_browser", "browser", "deny"),
        ("remote_mcp", "anything", "deny"),
        ("inline_function", "approve", "deny"),
        ("", "", "deny"),
    ],
)
def test_only_listed_tools_are_allowed(tool_type: str, tool_name: str, decision: str) -> None:
    assert handler.decide(event(tool_type, tool_name), table())["decision"] == decision


def test_without_code_interpreter_in_the_rules_it_is_denied() -> None:
    text = canonical(["todo_write"], code_interpreter=False)
    rules = handler.RulesTable(FakeDynamo({name_of(text): text}), "t")
    got = handler.decide(
        event("agentcore_code_interpreter", "code_interpreter", name_of(text)), rules
    )
    assert got["decision"] == "deny"


@pytest.mark.parametrize(
    "name",
    [
        "cordin_" + "0" * 32,  # well-formed, but no such rules
        "cordin_rules_v1",
        "",
        "cordin_" + "A" * 32,
    ],
)
def test_unknown_or_malformed_rule_names_deny(name: str) -> None:
    assert handler.decide(event("builtin", "todo_write", name), table())["decision"] == "deny"


def test_rules_that_do_not_match_their_name_raise_so_the_hook_denies() -> None:
    tampered = canonical(["todo_write", "shell"], code_interpreter=True)
    with pytest.raises(ValueError, match="do not match"):
        handler.decide(event("builtin", "shell"), table({NAME: tampered}))


def test_rules_are_cached_but_missing_rules_are_not() -> None:
    fake = FakeDynamo({NAME: RULES})
    rules = handler.RulesTable(fake, "t")
    missing = "cordin_" + "1" * 32
    for _ in range(3):
        handler.decide(event("builtin", "todo_write"), rules)
        handler.decide(event("builtin", "todo_write", missing), rules)
    assert fake.reads.count(NAME) == 1
    assert fake.reads.count(missing) == 3


def test_other_events_are_allowed_without_a_lookup() -> None:
    fake = FakeDynamo({})
    got = handler.decide(
        event("builtin", "shell", kind="after_tool_call"), handler.RulesTable(fake, "t")
    )
    assert got == {"decision": "allow"}
    assert fake.reads == []


def test_gateway_tools_need_no_rules() -> None:
    fake = FakeDynamo({})
    got = handler.decide(event("agentcore_gateway", "x___y", "bad"), handler.RulesTable(fake, "t"))
    assert got["decision"] == "allow"
    assert fake.reads == []


def test_a_denial_says_why_in_plain_words() -> None:
    got = handler.decide(event("builtin", "shell"), table())
    assert got["reason"] == "Cordin: this tool is not enabled for this agent version."
    assert len(got["reason"]) <= 1024  # the harness's limit


def test_tool_inputs_are_never_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handler, "_table", table())
    secret_input = event("builtin", "todo_write")
    secret_input["context"]["toolInput"] = {"todos": ["the-secret-plan"]}
    with caplog.at_level(logging.INFO):
        handler.lambda_handler(secret_input, None)
    text = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "the-secret-plan" not in text
    assert "allow" in text


def test_the_client_is_made_at_load_time_when_the_table_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 11 F75: the import and client belong to Lambda's init phase, not a call."""
    made: list[str] = []

    class FakeBoto3(ModuleType):
        def client(self, service: str) -> FakeDynamo:
            made.append(service)
            return FakeDynamo({})

    monkeypatch.setitem(sys.modules, "boto3", FakeBoto3("boto3"))
    monkeypatch.setenv("RULES_TABLE", "cordin-dev-tool-rules")
    loaded = _load()
    assert made == ["dynamodb"]
    assert loaded._table is not None


def test_without_a_table_nothing_is_made_at_load_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RULES_TABLE", raising=False)
    assert _load()._table is None
