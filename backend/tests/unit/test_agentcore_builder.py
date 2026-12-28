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
    spec_hash,
)
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuilderConfig, BuildError
from cordin.services.publishing import Retained
from tests.support.agents import make_spec

AGENT = "agt_" + "ab" * 16
NAME = "cordin_dev_" + "ab" * 12  # the agent's name
FAMILY = "cordin_dev_" + "ab" * 8 + "_"  # its harnesses' names start with this
CONFIG = BuilderConfig(
    region="us-east-1",
    account="000000000000",
    stage="dev",
    harness_prefix="cordin_dev_",
    role_path="/cordin/dev/agents/",
    boundary_arn="arn:aws:iam::000000000000:policy/cordin-dev-agent-boundary",
    discovery_url="https://issuer/.well-known/openid-configuration",
    member_client_id="bff",
    poll_seconds=0,
    role_retry_seconds=0,
)


def not_found(code: str = "ResourceNotFoundException") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "op")


class FakeControl:
    """Harnesses that are READY on the next read, with the settings they were created
    with."""

    def __init__(self) -> None:
        self.harnesses: dict[str, dict[str, Any]] = {}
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
            **kw,
            "harnessId": hid,
            "harnessName": kw["harnessName"],
            "arn": f"arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/{hid}",
            "status": "CREATE_FAILED" if failed else "READY",
            "failureReason": failed,
            "harnessVersion": "1",
        }
        return {"harness": dict(self.harnesses[hid])}

    def edit(self, harness_id: str) -> None:
        """An UpdateHarness from outside Cordin: a new version, now on DEFAULT."""
        h = self.harnesses[harness_id]
        h["harnessVersion"] = str(int(h["harnessVersion"]) + 1)

    def get_harness(self, harnessId: str) -> dict[str, Any]:  # noqa: N803
        if harnessId not in self.harnesses:
            raise not_found()
        return {"harness": dict(self.harnesses[harnessId])}

    def list_harnesses(self, **_: Any) -> dict[str, Any]:
        return {"harnesses": [dict(h) for h in self.harnesses.values()]}

    def delete_harness(self, harnessId: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append(("delete_harness", {"harnessId": harnessId}))
        if self.harnesses.get(harnessId, {}).get("status") == "CREATING":
            raise not_found("ConflictException")
        self.harnesses.pop(harnessId, None)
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
        id=f"dep_{n:08x}{0:024x}",  # harness names use the first 8 hex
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
    group = f"/aws/bedrock-agentcore/runtimes/harness_{FAMILY}00000001-AbCdE00001-DEFAULT"
    logs.groups[group] = None

    manifest, record = builder(aws).build(deployment(), version(), frozenset(), noop)

    role = iam.roles[f"cordin-dev-agent-{'ab' * 12}"]
    assert role["PermissionsBoundary"] == CONFIG.boundary_arn
    assert role["Path"] == "/cordin/dev/agents/"
    [create] = control.named("create_harness")
    assert create["harnessName"] == f"{FAMILY}00000001"
    assert create["executionRoleArn"] == role["Arn"]
    assert create["allowedTools"] == []
    assert create["clientToken"].startswith("dep-")
    assert f"harness_{FAMILY}*" in json.dumps(iam.policies[role["RoleName"]])
    assert record is not None
    assert (record.harness_name, record.role_arn) == (NAME, role["Arn"])
    assert (manifest.builder, manifest.harness_version) == ("agentcore_harness", "1")
    assert manifest.harness_id in control.harnesses
    assert manifest.harness_arn == control.harnesses[str(manifest.harness_id)]["arn"]
    assert manifest.endpoint == "DEFAULT"
    assert manifest.model_lifecycle == "ACTIVE"
    assert manifest.request_sha256 is not None
    assert set(logs.groups.values()) == {7}


def test_each_deployment_gets_its_own_harness_and_keeps_retained_models(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, iam, _ = aws
    first, record = builder(aws).build(deployment(1), version(1), frozenset(), noop)
    assert record is not None
    before = dict(control.harnesses[str(first.harness_id)])

    second, again = builder(aws).build(
        deployment(2), version(2), frozenset({"us.amazon.nova-micro-v1:0"}), noop
    )

    names = [c["harnessName"] for c in control.named("create_harness")]
    assert names == [f"{FAMILY}00000001", f"{FAMILY}00000002"]
    assert second.harness_id != first.harness_id
    assert control.harnesses[str(first.harness_id)] == before  # never updated
    assert again == record
    models = json.dumps(iam.policies[record.role_name])
    assert "nova-micro" in models
    assert "nova-2-lite" in models


def test_a_resumed_build_finds_its_harness_by_name(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    first, _ = builder(aws).build(deployment(), version(), frozenset(), noop)

    again, _ = builder(aws).build(deployment(), version(), frozenset(), noop)

    assert len(control.named("create_harness")) == 1
    assert again.harness_id == first.harness_id


def test_role_validation_failure_is_retried_after_deleting_the_failed_harness(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.fail_next_create = "Role validation failed for 'arn:...'"

    manifest, _ = builder(aws).build(deployment(), version(), frozenset(), noop)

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

    manifest, _ = builder(aws).build(deployment(), version(), frozenset(), noop)

    assert len(control.named("create_harness")) == 3
    assert manifest.harness_version == "1"


def test_role_rejections_stop_after_the_retries(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.reject_creates = 99

    with pytest.raises(ClientError):
        builder(aws).build(deployment(), version(), frozenset(), noop)
    assert len(control.named("create_harness")) == 5


def test_other_validation_errors_are_not_retried(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    control.reject_creates, control.reject_message = 1, "maxTokens must be at least 1"

    with pytest.raises(ClientError):
        builder(aws).build(deployment(), version(), frozenset(), noop)
    assert len(control.named("create_harness")) == 1


def test_other_build_failures_end_the_build(aws: tuple[FakeControl, FakeIam, FakeLogs]) -> None:
    control, _, _ = aws
    control.fail_next_create = "Invalid model configuration"

    with pytest.raises(BuildError, match="Invalid model configuration"):
        builder(aws).build(deployment(), version(), frozenset(), noop)
    assert len(control.named("create_harness")) == 1
    assert control.harnesses == {}  # nothing left to use up the harness quota


def test_promotion_only_checks_that_the_harness_is_as_built(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    manifest, _ = builder(aws).build(deployment(), version(), frozenset(), noop)
    calls = len(control.calls)

    promoted = builder(aws).promote(deployment(manifest=manifest), noop)

    assert promoted == manifest
    assert len(control.calls) == calls  # nothing is built or changed in AWS


@pytest.mark.parametrize("change", ["edited", "updating", "deleted"])
def test_a_harness_changed_after_the_build_is_not_promoted(
    aws: tuple[FakeControl, FakeIam, FakeLogs], change: str
) -> None:
    """DEFAULT serves the newest version, so what was approved must still be it."""
    control, _, _ = aws
    manifest, _ = builder(aws).build(deployment(), version(), frozenset(), noop)
    hid = str(manifest.harness_id)
    if change == "edited":
        control.edit(hid)
    elif change == "updating":
        control.harnesses[hid]["status"] = "UPDATING"
    else:
        del control.harnesses[hid]

    with pytest.raises(BuildError, match="after it was built"):
        builder(aws).promote(deployment(manifest=manifest), noop)


def test_promote_without_a_built_harness_fails(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    with pytest.raises(BuildError):
        builder(aws).promote(deployment(), noop)


def names(control: FakeControl) -> list[str]:
    return sorted(str(h["harnessName"]).removeprefix(FAMILY) for h in control.harnesses.values())


def test_release_deletes_the_harnesses_nothing_retained_uses(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    b = builder(aws)
    for n in (1, 2, 3):
        _, record = b.build(deployment(n), version(n), frozenset(), noop)
    control.create_harness(harnessName="cordin_dev_" + "cd" * 8 + "_00000001")  # another agent
    keep = Retained(deployments=frozenset({deployment(2).id, deployment(3).id}))

    b.release(record, lambda: keep, noop)

    assert names(control) == ["00000002", "00000003", "cordin_dev_" + "cd" * 8 + "_00000001"]


def test_release_never_deletes_a_harness_created_after_it_listed_them(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    """A new deployment can start while release runs: what is retained is read after
    the harnesses are listed, and only listed ones are deleted."""
    control, _, _ = aws
    b = builder(aws)
    _, record = b.build(deployment(1), version(1), frozenset(), noop)

    def retained() -> Retained:
        b.build(deployment(2), version(2), frozenset(), noop)
        return Retained()

    b.release(record, retained, noop)

    assert names(control) == ["00000002"]


def test_release_leaves_a_harness_still_being_created_or_deleted(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, _, _ = aws
    b = builder(aws)
    creating, record = b.build(deployment(1), version(1), frozenset(), noop)
    deleting, _ = b.build(deployment(2), version(2), frozenset(), noop)
    control.harnesses[str(creating.harness_id)]["status"] = "CREATING"
    control.harnesses[str(deleting.harness_id)]["status"] = "DELETING"

    b.release(record, Retained, noop)

    assert names(control) == ["00000001", "00000002"]
    assert [c["harnessId"] for c in control.named("delete_harness")] == [creating.harness_id]


def test_the_record_known_before_a_build_is_the_one_the_build_makes(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    b = builder(aws)
    _, built = b.build(deployment(1), version(1), frozenset(), noop)
    assert b.record_for(deployment(1).agent_id) == built


def test_cleanup_of_an_agent_that_never_got_a_role_touches_no_role(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    _, iam, _ = aws

    def refused(**_: Any) -> None:
        raise AssertionError("IAM refuses deletes of a role that does not exist")

    iam.delete_role = refused  # type: ignore[method-assign,assignment]
    iam.delete_role_policy = refused  # type: ignore[method-assign,assignment]
    b = builder(aws)
    b.cleanup(b.record_for(deployment(1).agent_id), noop)


def test_cleanup_deletes_everything_and_is_safe_to_repeat(
    aws: tuple[FakeControl, FakeIam, FakeLogs],
) -> None:
    control, iam, logs = aws
    b = builder(aws)
    b.build(deployment(1), version(1), frozenset(), noop)
    _, record = b.build(deployment(2), version(2), frozenset(), noop)
    assert record is not None
    for n in (1, 2, 9):  # 9: a harness already retired, whose logs stayed
        name = f"/aws/bedrock-agentcore/runtimes/harness_{FAMILY}{n:08x}-AbCdE-DEFAULT"
        logs.groups[name] = 7

    b.cleanup(record, noop)
    b.cleanup(record, noop)  # a resumed cleanup finds nothing left

    assert control.harnesses == {}
    assert iam.roles == {}
    assert iam.policies == {}
    assert logs.groups == {}
