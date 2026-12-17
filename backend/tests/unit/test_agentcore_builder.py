"""AgentCoreBuilder against fake AWS clients (Task 9, ADR-0009)."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cordin.domain.lifecycle import (
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    spec_hash,
)
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuilderConfig, BuildError
from tests.support.agents import make_spec

AGENT = "agt_" + "ab" * 16
NAME = "cordin_dev_" + "ab" * 12
CONFIG = BuilderConfig(
    region="us-east-1",
    account="000000000000",
    stage="dev",
    harness_prefix="cordin_dev_",
    role_path="/cordin/dev/agents/",
    boundary_arn="arn:aws:iam::000000000000:policy/cordin-dev-agent-boundary",
    discovery_url="https://issuer/.well-known/openid-configuration",
    allowed_clients=("bff", "invoker"),
    poll_seconds=0,
    role_retry_seconds=0,
)


def not_found(code: str = "ResourceNotFoundException") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "op")


class FakeControl:
    """Harnesses and endpoints that are READY on the next read."""

    def __init__(self) -> None:
        self.harnesses: dict[str, dict[str, Any]] = {}
        self.endpoints: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_next_create: str | None = None
        self.reject_creates = 0
        self.reject_message = "Role validation failed for 'arn:...'. Please verify the role"

    def create_harness(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("create_harness", kw))
        if self.reject_creates:
            self.reject_creates -= 1
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": self.reject_message}},
                "CreateHarness",
            )
        hid = f"{kw['harnessName']}-AbCdE{len(self.calls):05d}"
        failed = self.fail_next_create
        self.fail_next_create = None
        self.harnesses[hid] = {
            "harnessId": hid,
            "harnessName": kw["harnessName"],
            "arn": f"arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/{hid}",
            "status": "CREATE_FAILED" if failed else "READY",
            "failureReason": failed,
            "harnessVersion": "1",
        }
        self.endpoints[hid] = {"DEFAULT": {"endpointName": "DEFAULT", "status": "READY"}}
        return {"harness": dict(self.harnesses[hid])}

    def update_harness(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("update_harness", kw))
        h = self.harnesses[kw["harnessId"]]
        h["harnessVersion"] = str(int(h["harnessVersion"]) + 1)
        return {"harness": dict(h)}

    def get_harness(self, harnessId: str) -> dict[str, Any]:  # noqa: N803
        if harnessId not in self.harnesses:
            raise not_found()
        return {"harness": dict(self.harnesses[harnessId])}

    def list_harnesses(self, **_: Any) -> dict[str, Any]:
        return {"harnesses": [dict(h) for h in self.harnesses.values()]}

    def delete_harness(self, harnessId: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append(("delete_harness", {"harnessId": harnessId}))
        self.harnesses.pop(harnessId, None)
        return {}

    def list_harness_endpoints(self, harnessId: str) -> dict[str, Any]:  # noqa: N803
        return {"endpoints": list(self.endpoints.get(harnessId, {}).values())}

    def create_harness_endpoint(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("create_harness_endpoint", kw))
        self.endpoints[kw["harnessId"]][kw["endpointName"]] = {
            "endpointName": kw["endpointName"],
            "status": "READY",
            "liveVersion": kw["targetVersion"],
        }
        return {"endpoint": {}}

    def update_harness_endpoint(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("update_harness_endpoint", kw))
        self.endpoints[kw["harnessId"]][kw["endpointName"]]["liveVersion"] = kw["targetVersion"]
        return {"endpoint": {}}

    def get_harness_endpoint(self, harnessId: str, endpointName: str) -> dict[str, Any]:  # noqa: N803
        return {"endpoint": dict(self.endpoints[harnessId][endpointName])}

    def delete_harness_endpoint(self, harnessId: str, endpointName: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append(("delete_harness_endpoint", {"endpointName": endpointName}))
        del self.endpoints[harnessId][endpointName]
        return {}

    def named(self, op: str) -> list[dict[str, Any]]:
        return [kw for name, kw in self.calls if name == op]


class FakeIam:
    def __init__(self) -> None:
        self.roles: dict[str, dict[str, Any]] = {}
        self.policies: dict[str, dict[str, Any]] = {}

    def get_role(self, RoleName: str) -> dict[str, Any]:  # noqa: N803
        if RoleName not in self.roles:
            raise not_found("NoSuchEntity")
        return {"Role": self.roles[RoleName]}

    def create_role(self, **kw: Any) -> dict[str, Any]:
        role = {"Arn": f"arn:aws:iam::000000000000:role{kw['Path']}{kw['RoleName']}", **kw}
        self.roles[kw["RoleName"]] = role
        return {"Role": role}

    def update_assume_role_policy(self, **_: Any) -> None: ...

    def put_role_policy(self, RoleName: str, PolicyName: str, PolicyDocument: str) -> None:  # noqa: N803
        self.policies[RoleName] = json.loads(PolicyDocument)

    def delete_role_policy(self, RoleName: str, PolicyName: str) -> None:  # noqa: N803
        if self.policies.pop(RoleName, None) is None:
            raise not_found("NoSuchEntity")

    def delete_role(self, RoleName: str) -> None:  # noqa: N803
        if self.roles.pop(RoleName, None) is None:
            raise not_found("NoSuchEntity")


class FakeLogs:
    def __init__(self) -> None:
        self.groups: dict[str, int | None] = {}

    def get_paginator(self, _: str) -> "FakeLogs":
        return self

    def paginate(self, logGroupNamePrefix: str) -> list[dict[str, Any]]:  # noqa: N803
        return [
            {
                "logGroups": [
                    {"logGroupName": n, **({"retentionInDays": r} if r else {})}
                    for n, r in self.groups.items()
                    if n.startswith(logGroupNamePrefix)
                ]
            }
        ]

    def put_retention_policy(self, logGroupName: str, retentionInDays: int) -> None:  # noqa: N803
        self.groups[logGroupName] = retentionInDays

    def delete_log_group(self, logGroupName: str) -> None:  # noqa: N803
        del self.groups[logGroupName]


class FakeBedrock:
    def get_foundation_model(self, modelIdentifier: str) -> dict[str, Any]:  # noqa: N803
        assert modelIdentifier == "amazon.nova-2-lite-v1:0"
        return {"modelDetails": {"modelLifecycle": {"status": "ACTIVE"}}}


@pytest.fixture
def aws() -> tuple[FakeControl, FakeIam, FakeLogs]:
    return FakeControl(), FakeIam(), FakeLogs()


def builder(aws: tuple[FakeControl, FakeIam, FakeLogs]) -> AgentCoreBuilder:
    control, iam, logs = aws
    return AgentCoreBuilder(
        CONFIG, control=control, iam=iam, logs=logs, bedrock=FakeBedrock(), sleep=lambda _: None
    )


def version(number: int = 1, instructions: str = "Be brief.") -> AgentVersion:
    spec = make_spec(instructions=instructions)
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


def deployment(n: int = 1, **extra: Any) -> Deployment:
    return Deployment(
        id=f"dep_{n:032x}",
        tenant_id="ws-x",
        agent_id=AGENT,
        version=n,
        state=DeploymentState.BUILDING,
        publisher="u",
        created_at=datetime.now(UTC),
        **extra,
    )


def noop() -> None:
    return None


def test_first_build_creates_a_bounded_role_and_the_harness(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, iam, logs = aws
    logs.groups[f"/aws/bedrock-agentcore/runtimes/harness_{NAME}-AbCdE00001-DEFAULT"] = None

    manifest, record = builder(aws).build(deployment(), version(), None, frozenset(), noop)

    role = iam.roles[f"cordin-dev-agent-{'ab' * 12}"]
    assert role["PermissionsBoundary"] == CONFIG.boundary_arn
    assert role["Path"] == "/cordin/dev/agents/"
    [create] = control.named("create_harness")
    assert create["harnessName"] == NAME
    assert create["executionRoleArn"] == role["Arn"]
    assert create["allowedTools"] == []
    assert create["clientToken"].startswith("dep-")
    assert record is not None
    assert (record.harness_name, record.role_arn) == (NAME, role["Arn"])
    assert (manifest.builder, manifest.harness_version) == ("agentcore_harness", "1")
    assert manifest.harness_arn == record.harness_arn
    assert manifest.model_lifecycle == "ACTIVE"
    assert manifest.request_sha256 is not None
    assert set(logs.groups.values()) == {7}


def test_next_build_updates_the_harness_and_keeps_retained_models(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, iam, _ = aws
    _, record = builder(aws).build(deployment(1), version(1), None, frozenset(), noop)
    assert record is not None

    manifest, again = builder(aws).build(
        deployment(2), version(2), record, frozenset({"us.amazon.nova-micro-v1:0"}), noop
    )

    assert len(control.named("create_harness")) == 1
    [update] = control.named("update_harness")
    assert update["harnessId"] == record.harness_id
    assert update["allowedTools"] == []
    assert manifest.harness_version == "2"
    assert again == record
    models = json.dumps(iam.policies[record.role_name])
    assert "nova-micro" in models
    assert "nova-2-lite" in models


def test_a_resumed_build_finds_the_harness_by_name(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    builder(aws).build(deployment(1), version(1), None, frozenset(), noop)

    _, record = builder(aws).build(deployment(2), version(2), None, frozenset(), noop)

    assert len(control.named("create_harness")) == 1
    assert len(control.named("update_harness")) == 1
    assert record is not None


def test_role_validation_failure_is_retried_after_deleting_the_failed_harness(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.fail_next_create = "Role validation failed for 'arn:...'"

    manifest, _ = builder(aws).build(deployment(), version(), None, frozenset(), noop)

    creates = control.named("create_harness")
    assert len(creates) == 2
    assert creates[0]["clientToken"] != creates[1]["clientToken"]
    assert len(control.named("delete_harness")) == 1
    assert manifest.harness_version == "1"


def test_an_immediate_role_rejection_is_retried_too(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    """Seen live (Task 9): CreateHarness itself rejects a role created a second ago."""
    control, _, _ = aws
    control.reject_creates = 2

    manifest, _ = builder(aws).build(deployment(), version(), None, frozenset(), noop)

    assert len(control.named("create_harness")) == 3
    assert manifest.harness_version == "1"


def test_role_rejections_stop_after_the_retries(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.reject_creates = 99

    with pytest.raises(ClientError):
        builder(aws).build(deployment(), version(), None, frozenset(), noop)
    assert len(control.named("create_harness")) == 5


def test_other_validation_errors_are_not_retried(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.reject_creates, control.reject_message = 1, "maxTokens must be at least 1"

    with pytest.raises(ClientError):
        builder(aws).build(deployment(), version(), None, frozenset(), noop)
    assert len(control.named("create_harness")) == 1


def test_other_build_failures_end_the_build(aws: tuple[FakeControl, FakeIam, FakeLogs]) -> None:
    control, _, _ = aws
    control.fail_next_create = "Invalid model configuration"

    with pytest.raises(BuildError, match="Invalid model configuration"):
        builder(aws).build(deployment(), version(), None, frozenset(), noop)
    assert len(control.named("create_harness")) == 1


def test_promotion_creates_then_updates_the_slot(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    manifest, record = builder(aws).build(deployment(1), version(1), None, frozenset(), noop)
    first = deployment(1, manifest=manifest, endpoint="slot_a")

    promoted = builder(aws).promote(first, record, noop)
    m2, _ = builder(aws).build(deployment(2), version(2), record, frozenset(), noop)
    builder(aws).promote(deployment(2, manifest=m2, endpoint="slot_a"), record, noop)

    assert promoted.endpoint == "slot_a"
    [created] = control.named("create_harness_endpoint")
    assert (created["endpointName"], created["targetVersion"]) == ("slot_a", "1")
    [updated] = control.named("update_harness_endpoint")
    assert (updated["endpointName"], updated["targetVersion"]) == ("slot_a", "2")
    assert record is not None
    assert control.endpoints[record.harness_id]["slot_a"]["liveVersion"] == "2"


def test_cleanup_deletes_everything_and_is_safe_to_repeat(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, iam, logs = aws
    manifest, record = builder(aws).build(deployment(), version(), None, frozenset(), noop)
    assert record is not None
    builder(aws).promote(deployment(manifest=manifest, endpoint="slot_a"), record, noop)
    logs.groups[f"/aws/bedrock-agentcore/runtimes/harness_{NAME}-AbCdE00001-slot_a"] = 7

    builder(aws).cleanup(record, noop)
    builder(aws).cleanup(record, noop)  # a resumed cleanup finds nothing left

    assert control.harnesses == {}
    assert [c["endpointName"] for c in control.named("delete_harness_endpoint")] == ["slot_a"]
    assert iam.roles == {}
    assert iam.policies == {}
    assert logs.groups == {}


def test_promote_without_a_built_version_fails(aws: tuple[FakeControl, FakeIam, FakeLogs]) -> None:
    record = HarnessRecord(
        harness_name=NAME, harness_id="h", harness_arn="a", role_name="r", role_arn="ra"
    )
    with pytest.raises(BuildError):
        builder(aws).promote(deployment(endpoint="slot_a"), record, noop)
