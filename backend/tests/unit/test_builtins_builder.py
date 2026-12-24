"""The builder with built-in tools (Task 11): rules before the harness, role grants kept
for retained versions, the manifest's rules name, and drift of hooks and rules."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from cordin.domain.builtins import BuiltinTool, ToolRules
from cordin.domain.lifecycle import AgentVersion, DeploymentState, Manifest, spec_hash
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuildError
from tests.support.agents import make_spec
from tests.unit.test_agentcore_builder import (
    AGENT,
    CONFIG,
    FakeBedrock,
    FakeControl,
    FakeIam,
    FakeLogs,
    deployment,
    noop,
)

HOOK_ARN = "arn:aws:lambda:us-east-1:000000000000:function:cordin-dev-tool-hook"


class VersionedControl(FakeControl):
    """Keeps each harness version's request, so drift can read it back."""

    def __init__(self) -> None:
        super().__init__()
        self.versions: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: list[str] = []

    def create_harness(self, **kw: Any) -> dict[str, Any]:
        self.events.append("create_harness")
        out = super().create_harness(**kw)
        self.versions[(out["harness"]["harnessId"], "1")] = kw
        return out

    def update_harness(self, **kw: Any) -> dict[str, Any]:
        self.events.append("update_harness")
        out = super().update_harness(**kw)
        self.versions[(kw["harnessId"], out["harness"]["harnessVersion"])] = kw
        return out

    def get_harness(self, harnessId: str, harnessVersion: str | None = None) -> dict[str, Any]:  # noqa: N803
        found = super().get_harness(harnessId)
        if harnessVersion is not None:
            found["harness"] = {**found["harness"], **self.versions[(harnessId, harnessVersion)]}
        return found


class FakeRules:
    def __init__(self, events: list[str]) -> None:
        self.items: dict[str, str] = {}
        self.events = events

    def put(self, rules: ToolRules) -> None:
        self.events.append("put_rules")
        self.items.setdefault(rules.name, rules.canonical())

    def get(self, name: str) -> ToolRules | None:
        text = self.items.get(name)
        return ToolRules.model_validate_json(text) if text else None


@pytest.fixture
def control() -> VersionedControl:
    return VersionedControl()


@pytest.fixture
def iam() -> FakeIam:
    return FakeIam()


@pytest.fixture
def rules(control: VersionedControl) -> FakeRules:
    return FakeRules(control.events)


def make(
    control: VersionedControl, iam: FakeIam, rules: FakeRules | None, hook: str | None = HOOK_ARN
) -> AgentCoreBuilder:
    return AgentCoreBuilder(
        CONFIG,
        control=control,
        iam=iam,
        logs=FakeLogs(),
        bedrock=FakeBedrock(),
        tool_hook_arn=hook,
        tool_rules=rules,
        sleep=lambda _: None,
    )


def version(number: int, builtins: list[str]) -> AgentVersion:
    spec = make_spec().model_copy(update={"builtin_tools": [BuiltinTool(b) for b in builtins]})
    return AgentVersion(
        tenant_id="ws-x",
        agent_id=AGENT,
        number=number,
        spec=spec,
        spec_hash=spec_hash(spec),
        draft_revision=number,
        created_by="u",
        created_at=datetime.now(UTC),
    )


def sids(iam: FakeIam, role: str) -> set[str]:
    return {s["Sid"] for s in iam.policies[role]["Statement"]}


def test_rules_are_stored_before_the_harness_that_names_them(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    v = version(1, ["todo_write", "code_interpreter"])
    manifest, record = make(control, iam, rules).build(deployment(1), v, None, frozenset(), noop)

    assert control.events.index("put_rules") < control.events.index("create_harness")
    expected = ToolRules.of(v.builtin_tools)
    assert manifest.tool_rules_name == expected.name
    assert rules.get(expected.name) == expected
    [create] = control.named("create_harness")
    assert create["hooks"][0]["beforeToolCall"]["name"] == expected.name
    assert record is not None
    assert {"ToolHook", "ManagedCodeInterpreter"} <= sids(iam, record.role_name)


def test_a_version_without_built_ins_has_no_hook_grants_or_rules(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    manifest, record = make(control, iam, rules).build(
        deployment(1), version(1, []), None, frozenset(), noop
    )
    assert manifest.tool_rules_name is None
    assert rules.items == {}
    assert record is not None
    assert not {"ToolHook", "ManagedCodeInterpreter"} & sids(iam, record.role_name)


def test_grants_stay_while_a_retained_version_still_uses_built_ins(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    """v1 (live) uses Code Interpreter; v2 drops it. The shared role keeps the grant until
    v1 is no longer retained, or v1 would break while v2 is built (ADR-0009)."""
    b = make(control, iam, rules)
    _, record = b.build(deployment(1), version(1, ["code_interpreter"]), None, frozenset(), noop)
    assert record is not None

    manifest, _ = b.build(
        deployment(2),
        version(2, []),
        record,
        frozenset(),
        noop,
        retained_builtins=frozenset({BuiltinTool.CODE_INTERPRETER}),
    )

    assert manifest.tool_rules_name is None
    assert {"ToolHook", "ManagedCodeInterpreter"} <= sids(iam, record.role_name)
    [update] = control.named("update_harness")
    assert update["hooks"] == []  # v2's own harness version has no hook

    b.build(deployment(3), version(3, []), record, frozenset(), noop)
    assert not {"ToolHook", "ManagedCodeInterpreter"} & sids(iam, record.role_name)


@pytest.mark.parametrize(("hook", "with_rules"), [(None, True), (HOOK_ARN, False)])
def test_built_ins_without_the_hook_stack_fail_the_build(
    control: VersionedControl, iam: FakeIam, hook: str | None, with_rules: bool
) -> None:
    b = make(control, iam, FakeRules([]) if with_rules else None, hook=hook)
    with pytest.raises(BuildError, match="tool hook"):
        b.build(deployment(1), version(1, ["todo_write"]), None, frozenset(), noop)
    assert control.named("create_harness") == []


# ----------------------------------------------------------------- drift


def built(
    control: VersionedControl, iam: FakeIam, rules: FakeRules, builtins: list[str]
) -> tuple[AgentCoreBuilder, Any, Any, AgentVersion]:
    b = make(control, iam, rules)
    v = version(1, builtins)
    manifest, record = b.build(deployment(1), v, None, frozenset(), noop)
    live = deployment(1).model_copy(update={"state": DeploymentState.LIVE, "manifest": manifest})
    return b, record, live, v


def resources(b: AgentCoreBuilder, record: Any, live: Any, v: AgentVersion) -> list[str]:
    return sorted(f.resource for f in b.drift(record, [(live, v)]))


def test_no_drift_right_after_a_build_with_built_ins(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    b, record, live, v = built(control, iam, rules, ["todo_write", "code_interpreter"])
    assert b.drift(record, [(live, v)]) == []


def test_a_removed_or_swapped_hook_is_drift(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    b, record, live, v = built(control, iam, rules, ["todo_write"])
    stored = control.versions[(record.harness_id, "1")]
    stored["hooks"] = []
    assert resources(b, record, live, v) == ["harness version 1 hooks"]
    stored["hooks"] = [{"beforeToolCall": {"name": "cordin_" + "0" * 32, "target": {}}}]
    [finding] = b.drift(record, [(live, v)])
    assert (finding.expected, finding.actual) == (
        live.manifest.tool_rules_name,
        "cordin_" + "0" * 32,
    )


def test_missing_or_changed_rules_are_drift(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    b, record, live, v = built(control, iam, rules, ["todo_write"])
    name = live.manifest.tool_rules_name
    rules.items[name] = ToolRules.of(
        [BuiltinTool.TODO_WRITE, BuiltinTool.CODE_INTERPRETER]
    ).canonical()
    [changed] = b.drift(record, [(live, v)])
    assert (changed.resource, changed.actual) == (f"tool rules {name}", "changed")
    del rules.items[name]
    [missing] = b.drift(record, [(live, v)])
    assert missing.actual == "missing"


def test_an_added_built_in_selector_is_drift(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    b, record, live, v = built(control, iam, rules, ["todo_write"])
    control.versions[(record.harness_id, "1")]["allowedTools"] = ["shell", "todo_write"]
    assert resources(b, record, live, v) == ["harness version 1 allowed tools"]


def test_a_manifest_from_before_task_11_expects_no_hook(
    control: VersionedControl, iam: FakeIam, rules: FakeRules
) -> None:
    b, record, live, v = built(control, iam, rules, [])
    assert isinstance(live.manifest, Manifest)
    assert live.manifest.tool_rules_name is None
    assert b.drift(record, [(live, v)]) == []
    assert json.dumps(control.versions[(record.harness_id, "1")]["hooks"]) == "[]"
