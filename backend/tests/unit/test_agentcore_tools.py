"""The tool gateway's AWS side and the builder with tools, against fake clients
(Task 10, ADR-0004a)."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cordin.domain.connectors import (
    ApiKeyAuth,
    Connector,
    ConnectorRevision,
    CredentialLocation,
    Operation,
    RevisionStatus,
    schema_sha256,
)
from cordin.domain.drift import DriftClass
from cordin.domain.lifecycle import AgentVersion, DeploymentState, PinnedTool
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuildError
from cordin.integrations.agentcore_tools import (
    AgentCoreTools,
    Credential,
    ToolBackendError,
    ToolsConfig,
)
from tests.unit.test_agentcore_builder import (
    CONFIG,
    NAME,
    FakeBedrock,
    FakeControl,
    FakeIam,
    FakeLogs,
    deployment,
    noop,
    not_found,
    version,
)

GATEWAY_ID = "cordin-dev-tools-abcdefghij"
GATEWAY = f"arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/{GATEWAY_ID}"
TOOLS_CONFIG = ToolsConfig(
    stage="dev",
    gateway_id=GATEWAY_ID,
    gateway_arn=GATEWAY,
    policy_engine_id="cordin_dev_tools-abcdefghij",
    secret_prefix="cordin/dev/connectors/",
    provider_prefix="cordin-dev-",
    poll_seconds=0,
)
NOW = datetime(2026, 12, 19, tzinfo=UTC)


class ToolControl(FakeControl):
    """Adds gateway targets, credential providers, policies and harness versions."""

    def __init__(self) -> None:
        super().__init__()
        self.targets: dict[str, dict[str, Any]] = {}
        self.providers: dict[str, dict[str, Any]] = {}
        self.policies: dict[str, dict[str, Any]] = {}
        self.harness_versions: dict[tuple[str, str], dict[str, Any]] = {}
        self.target_status = "READY"
        self.target_reason: list[str] = []

    # harness versions keep what each create or update set
    def create_harness(self, **kw: Any) -> dict[str, Any]:
        made = super().create_harness(**kw)
        hid = made["harness"]["harnessId"]
        self.harness_versions[(hid, "1")] = dict(kw)
        return made

    def update_harness(self, **kw: Any) -> dict[str, Any]:
        made = super().update_harness(**kw)
        self.harness_versions[(kw["harnessId"], made["harness"]["harnessVersion"])] = dict(kw)
        return made

    def get_harness(self, harnessId: str, harnessVersion: str | None = None) -> dict[str, Any]:  # noqa: N803
        found = super().get_harness(harnessId)
        if harnessVersion is not None:
            settings = self.harness_versions.get((harnessId, harnessVersion))
            if settings is None:
                raise not_found()
            found["harness"] = {**found["harness"], **settings}
        return found

    # targets
    def list_gateway_targets(self, gatewayIdentifier: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        assert gatewayIdentifier in (GATEWAY_ID, "cordin-dev-user-tools-abcdefghij")
        return {
            "items": [{"targetId": t["targetId"], "name": t["name"]} for t in self.targets.values()]
        }

    def get_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:  # noqa: N803
        if targetId not in self.targets:
            raise not_found()
        return dict(self.targets[targetId])

    def create_gateway_target(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("create_gateway_target", kw))
        tid = f"T{len(self.targets):09d}"
        self.targets[tid] = {
            "targetId": tid,
            "name": kw["name"],
            "status": self.target_status,
            "statusReasons": self.target_reason,
            "targetConfiguration": kw["targetConfiguration"],
            "credentialProviderConfigurations": kw.get("credentialProviderConfigurations", []),
        }
        return {"targetId": tid}

    def delete_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append(("delete_gateway_target", {"targetId": targetId}))
        self.targets.pop(targetId, None)
        return {}

    # credential providers
    def get_api_key_credential_provider(self, name: str) -> dict[str, Any]:
        if name not in self.providers:
            raise not_found()
        return self.providers[name]

    def create_api_key_credential_provider(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("create_api_key_credential_provider", kw))
        vault = "arn:aws:acps:us-east-1:000000000000:token-vault/default"
        arn = f"{vault}/apikeycredentialprovider/{kw['name']}"
        self.providers[kw["name"]] = {**kw, "credentialProviderArn": arn}
        return self.providers[kw["name"]]

    def update_api_key_credential_provider(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("update_api_key_credential_provider", kw))
        self.providers[kw["name"]].update(kw)
        return self.providers[kw["name"]]

    def delete_api_key_credential_provider(self, name: str) -> dict[str, Any]:
        if self.providers.pop(name, None) is None:
            raise not_found()
        return {}

    # policies
    def list_policies(self, policyEngineId: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        return {"policies": [dict(p) for p in self.policies.values()]}

    def get_policy(self, policyEngineId: str, policyId: str) -> dict[str, Any]:  # noqa: N803
        if policyId not in self.policies:
            raise not_found()
        return dict(self.policies[policyId])

    def create_policy(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("create_policy", kw))
        pid = f"{kw['name']}-{len(self.policies):010d}"
        self.policies[pid] = {
            "policyId": pid,
            "name": kw["name"],
            "status": "ACTIVE",
            "definition": kw["definition"],
        }
        return {"policyId": pid}

    def update_policy(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("update_policy", kw))
        self.policies[kw["policyId"]]["definition"] = kw["definition"]
        return {}

    def delete_policy(self, policyEngineId: str, policyId: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append(("delete_policy", {"policyId": policyId}))
        if self.policies.pop(policyId, None) is None:
            raise not_found()
        return {}


class FakeSecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def _arn(self, name: str) -> str:
        return f"arn:aws:secretsmanager:us-east-1:000000000000:secret:{name}-AbCdEf"

    def create_secret(self, Name: str, SecretString: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        if Name in self.values:
            raise ClientError({"Error": {"Code": "ResourceExistsException"}}, "CreateSecret")
        self.values[Name] = SecretString
        return {"ARN": self._arn(Name)}

    def put_secret_value(self, SecretId: str, SecretString: str) -> dict[str, Any]:  # noqa: N803
        self.values[SecretId] = SecretString
        return {"ARN": self._arn(SecretId)}

    def delete_secret(self, SecretId: str, ForceDeleteWithoutRecovery: bool) -> dict[str, Any]:  # noqa: N803
        assert ForceDeleteWithoutRecovery
        if self.values.pop(SecretId, None) is None:
            raise not_found()
        return {}


@pytest.fixture
def control() -> ToolControl:
    return ToolControl()


@pytest.fixture
def secrets() -> FakeSecrets:
    return FakeSecrets()


def tools(control: ToolControl, secrets: FakeSecrets) -> AgentCoreTools:
    return AgentCoreTools(TOOLS_CONFIG, control=control, secrets=secrets, sleep=lambda _: None)


def connector(auth: bool = True) -> Connector:
    return Connector(
        id="con_" + "c" * 24,
        tenant_id="ws-x",
        name="Example",
        description="",
        auth=ApiKeyAuth(CredentialLocation.HEADER, "X-API-Key", "Bearer ") if auth else None,
        current_revision=0,
        created_by="u",
        created_at=NOW,
        updated_at=NOW,
    )


def revision(number: int = 1, target: str = "r0123456789") -> ConnectorRevision:
    return ConnectorRevision(
        connector_id="con_" + "c" * 24,
        number=number,
        target_name=target,
        schema_sha256="0" * 64,
        server_url="https://api.example.com",
        operations=(Operation("getAnything", "GET", "/x", ""),),
        status=RevisionStatus.CREATING,
        created_by="u",
        created_at=NOW,
    )


# ---------------------------------------------------------------------- credentials


def test_a_key_is_stored_in_its_own_secret_behind_an_external_provider(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    credential = tools(control, secrets).put_credential("ws-x", "con_" + "c" * 24, "sk-1")

    name = "cordin/dev/connectors/ws-x/con_" + "c" * 24
    assert json.loads(secrets.values[name]) == {"api_key": "sk-1"}
    [created] = control.named("create_api_key_credential_provider")
    assert created["name"] == "cordin-dev-con-" + "c" * 24
    assert created["apiKeySecretSource"] == "EXTERNAL"
    assert created["apiKeySecretConfig"] == {
        "secretId": credential.secret_arn,
        "jsonKey": "api_key",
    }
    assert "apiKey" not in created  # the key itself never goes to the provider API
    assert credential.provider_arn.endswith("/cordin-dev-con-" + "c" * 24)


def test_a_new_key_replaces_the_secret_value_and_keeps_the_provider(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    t = tools(control, secrets)
    first = t.put_credential("ws-x", "con_" + "c" * 24, "sk-1")
    second = t.put_credential("ws-x", "con_" + "c" * 24, "sk-2")

    assert first == second
    assert len(control.named("create_api_key_credential_provider")) == 1
    assert len(control.named("update_api_key_credential_provider")) == 1
    assert "sk-2" in secrets.values["cordin/dev/connectors/ws-x/con_" + "c" * 24]


def test_deleting_a_credential_is_safe_to_repeat(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    t = tools(control, secrets)
    t.put_credential("ws-x", "con_" + "c" * 24, "sk-1")
    t.delete_credential("ws-x", "con_" + "c" * 24)
    t.delete_credential("ws-x", "con_" + "c" * 24)
    assert (control.providers, secrets.values) == ({}, {})


# ---------------------------------------------------------------------- targets


def test_a_revision_becomes_one_target_with_its_key_settings(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    credential = Credential(provider_arn="arn:aws:acps:p", secret_arn="arn:aws:secretsmanager:s")
    target_id = tools(control, secrets).create_target(
        connector(), revision(), '{"x":1}', credential
    )

    [created] = control.named("create_gateway_target")
    assert created["name"] == "r0123456789"
    assert created["targetConfiguration"] == {
        "mcp": {"openApiSchema": {"inlinePayload": '{"x":1}'}}
    }
    assert created["credentialProviderConfigurations"] == [
        {
            "credentialProviderType": "API_KEY",
            "credentialProvider": {
                "apiKeyCredentialProvider": {
                    "providerArn": "arn:aws:acps:p",
                    "credentialParameterName": "X-API-Key",
                    "credentialLocation": "HEADER",
                    "credentialPrefix": "Bearer ",
                }
            },
        }
    ]
    assert control.targets[target_id]["name"] == "r0123456789"


def test_an_api_without_a_key_gets_no_credential_configuration(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    tools(control, secrets).create_target(connector(auth=False), revision(), "{}", None)
    [created] = control.named("create_gateway_target")
    assert "credentialProviderConfigurations" not in created


def test_a_repeated_create_finds_the_target_by_name(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    t = tools(control, secrets)
    first = t.create_target(connector(auth=False), revision(), "{}", None)
    again = t.create_target(connector(auth=False), revision(), "{}", None)
    assert first == again
    assert len(control.named("create_gateway_target")) == 1


def test_a_failed_target_reports_awss_reason_without_the_account(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    control.target_status = "FAILED"
    control.target_reason = ["Schema invalid for arn:aws:iam::123456789012:role/x"]

    with pytest.raises(ToolBackendError) as caught:
        tools(control, secrets).create_target(connector(auth=False), revision(), "{}", None)
    assert "Schema invalid" in str(caught.value)
    assert "123456789012" not in str(caught.value)


def test_a_key_connector_without_a_stored_key_fails(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    with pytest.raises(ToolBackendError, match="no stored API key"):
        tools(control, secrets).create_target(connector(), revision(), "{}", None)


# ---------------------------------------------------------------------- builder with tools


PINNED = [
    PinnedTool(
        connector_id="con_" + "c" * 24,
        revision=1,
        target_name="r0123456789",
        target_id="T000000000",
        schema_sha256="",
        operations=["getAnything"],
    )
]


def with_tools(v: AgentVersion, pinned: list[PinnedTool]) -> AgentVersion:
    return v.model_copy(update={"tools": pinned})


@pytest.fixture
def pinned(control: ToolControl, secrets: FakeSecrets) -> list[PinnedTool]:
    """One ready target, as a connector revision would have created it."""
    schema = '{"openapi":"3.0.3"}'
    target_id = tools(control, secrets).create_target(
        connector(auth=False), revision(), schema, None
    )
    control.calls.clear()
    return [
        PINNED[0].model_copy(
            update={"target_id": target_id, "schema_sha256": schema_sha256(schema)}
        )
    ]


def tool_builder(
    control: ToolControl, iam: FakeIam, logs: FakeLogs, secrets: FakeSecrets
) -> AgentCoreBuilder:
    return AgentCoreBuilder(
        CONFIG,
        control=control,
        iam=iam,
        logs=logs,
        bedrock=FakeBedrock(),
        tools=tools(control, secrets),
        sleep=lambda _: None,
    )


def test_a_version_with_tools_gets_its_policy_before_its_harness(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    iam = FakeIam()
    manifest, record = tool_builder(control, iam, FakeLogs(), secrets).build(
        deployment(), with_tools(version(), pinned), None, frozenset(), noop
    )

    order = [name for name, _ in control.calls]
    assert order.index("create_policy") < order.index("create_harness")
    [policy] = control.named("create_policy")
    role = f"cordin-dev-agent-{'ab' * 12}"
    assert policy["name"] == f"{NAME}_v1"
    statement = policy["definition"]["cedar"]["statement"]
    assert f'AgentCore::IamEntity::"arn:aws:sts::000000000000:assumed-role/{role}"' in statement
    assert 'AgentCore::Action::"r0123456789___getAnything"' in statement
    assert policy["validationMode"] == "FAIL_ON_ANY_FINDINGS"
    [create] = control.named("create_harness")
    assert create["allowedTools"] == ["@tools/r0123456789___getAnything"]
    assert create["tools"][0]["config"]["agentCoreGateway"]["gatewayArn"] == GATEWAY
    assert "bedrock-agentcore:InvokeGateway" in json.dumps(iam.policies[role])
    assert manifest.gateway_arn == GATEWAY
    assert manifest.tool_policy_id is not None
    assert manifest.tool_policy_sha256 is not None
    assert record is not None


def test_a_version_without_tools_gets_no_policy_but_may_still_reach_the_gateway(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    """Retained versions sharing the role may have tools; Cedar denies the rest."""
    iam = FakeIam()
    manifest, _ = tool_builder(control, iam, FakeLogs(), secrets).build(
        deployment(), version(), None, frozenset(), noop
    )
    assert control.named("create_policy") == []
    assert (manifest.gateway_arn, manifest.tool_policy_id) == (None, None)
    assert control.named("create_harness")[0]["tools"] == []


def test_a_missing_target_fails_the_build_before_anything_is_created(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    control.targets.clear()
    with pytest.raises(BuildError, match="not available"):
        tool_builder(control, FakeIam(), FakeLogs(), secrets).build(
            deployment(), with_tools(version(), pinned), None, frozenset(), noop
        )
    assert control.named("create_policy") == control.named("create_harness") == []


def test_tools_without_a_gateway_fail_the_build(
    control: ToolControl, pinned: list[PinnedTool]
) -> None:
    b = AgentCoreBuilder(
        CONFIG, control=control, iam=FakeIam(), logs=FakeLogs(), bedrock=FakeBedrock()
    )
    with pytest.raises(BuildError, match="no tool gateway"):
        b.build(deployment(), with_tools(version(), pinned), None, frozenset(), noop)


def test_a_rebuild_reuses_the_policy(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b = tool_builder(control, FakeIam(), FakeLogs(), secrets)
    b.build(deployment(), with_tools(version(), pinned), None, frozenset(), noop)
    b.build(deployment(), with_tools(version(), pinned), None, frozenset(), noop)
    assert len(control.named("create_policy")) == 1
    assert control.named("update_policy") == []


def test_release_keeps_only_retained_versions_policies(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b = tool_builder(control, FakeIam(), FakeLogs(), secrets)
    _, record = b.build(deployment(1), with_tools(version(1), pinned), None, frozenset(), noop)
    b.build(deployment(2), with_tools(version(2), pinned), record, frozenset(), noop)
    control.policies["other_agent_v1-0000000099"] = {
        "policyId": "other_agent_v1-0000000099",
        "name": "other_agent_v1",
    }
    assert record is not None

    b.release(record, frozenset({2}), noop)

    assert sorted(p["name"] for p in control.policies.values()) == [f"{NAME}_v2", "other_agent_v1"]
    b.cleanup(record, noop)
    assert [p["name"] for p in control.policies.values()] == ["other_agent_v1"]


# ---------------------------------------------------------------------- drift


def built(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> tuple[AgentCoreBuilder, Any, AgentVersion]:
    b = tool_builder(control, FakeIam(), FakeLogs(), secrets)
    v = with_tools(version(), pinned)
    manifest, record = b.build(deployment(), v, None, frozenset(), noop)
    live = deployment(manifest=manifest, endpoint="slot_a")
    promoted = b.promote(live, record, noop)
    live = live.model_copy(update={"manifest": promoted, "state": DeploymentState.LIVE})
    return b, (record, live), v


def test_no_drift_right_after_a_build(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b, (record, live), v = built(control, secrets, pinned)
    assert b.drift(record, [(live, v)]) == []


def test_drift_finds_out_of_band_changes(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b, (record, live), v = built(control, secrets, pinned)
    control.endpoints[record.harness_id]["slot_a"]["liveVersion"] = "9"
    control.targets[pinned[0].target_id]["targetConfiguration"] = {
        "mcp": {"openApiSchema": {"inlinePayload": '{"changed":true}'}}
    }
    policy_id = live.manifest.tool_policy_id
    control.policies[policy_id]["definition"] = {
        "cedar": {"statement": "permit(principal, action, resource);"}
    }
    hv = (record.harness_id, live.manifest.harness_version)
    control.harness_versions[hv]["allowedTools"] = ["*"]

    findings = b.drift(record, [(live, v)])

    assert {f.drift_class for f in findings} == {DriftClass.OUT_OF_BAND}
    resources = sorted(f.resource for f in findings)
    assert resources == sorted(
        [
            "endpoint slot_a",
            "harness version 1 allowed tools",
            "target r0123456789 schema",
            f"tool policy {policy_id} statement",
        ]
    )
    assert all(f.blocking for f in findings)


def test_role_and_gateway_drift_name_resources_without_arns(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    """Findings reach every viewer; ARNs would show Cordin's AWS account (Task 10d)."""
    b, (record, live), v = built(control, secrets, pinned)
    hv = (record.harness_id, live.manifest.harness_version)
    version = control.harness_versions[hv]
    version["executionRoleArn"] = "arn:aws:iam::000000000000:role/cordin/dev/agents/other"
    version["tools"][0]["config"]["agentCoreGateway"]["gatewayArn"] = (
        "arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/elsewhere"
    )

    findings = {f.resource: f for f in b.drift(record, [(live, v)])}

    role = findings["harness version 1 role"]
    tools = findings["harness version 1 tools"]
    assert role.actual == "other"
    assert tools.actual == "elsewhere"
    for f in (role, tools):
        assert "arn:" not in f.expected + f.actual
        assert "000000000000" not in f.expected + f.actual


def test_drift_finds_deleted_resources(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b, (record, live), v = built(control, secrets, pinned)
    control.targets.clear()
    control.policies.clear()
    del control.endpoints[record.harness_id]["slot_a"]

    def missing_endpoint(harnessId: str, endpointName: str) -> dict[str, Any]:  # noqa: N803
        raise not_found()

    control.get_harness_endpoint = missing_endpoint  # type: ignore[method-assign]

    actual = {(f.resource.split(" ")[0], f.actual) for f in b.drift(record, [(live, v)])}
    assert actual == {("endpoint", "missing"), ("target", "missing"), ("tool", "missing")}


def test_a_retired_model_is_a_warning_not_a_block(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b, (record, live), v = built(control, secrets, pinned)

    class LegacyBedrock(FakeBedrock):
        def get_foundation_model(self, modelIdentifier: str) -> dict[str, Any]:  # noqa: N803
            return {"modelDetails": {"modelLifecycle": {"status": "LEGACY"}}}

    b._bedrock = LegacyBedrock()
    [finding] = b.drift(record, [(live, v)])
    assert (finding.drift_class, finding.actual, finding.blocking) == (
        DriftClass.MODEL_LIFECYCLE,
        "LEGACY",
        False,
    )


def test_a_candidate_awaiting_approval_is_not_checked_for_an_endpoint(
    control: ToolControl, secrets: FakeSecrets, pinned: list[PinnedTool]
) -> None:
    b = tool_builder(control, FakeIam(), FakeLogs(), secrets)
    v = with_tools(version(), pinned)
    manifest, record = b.build(deployment(), v, None, frozenset(), noop)
    waiting = deployment(manifest=manifest).model_copy(
        update={"state": DeploymentState.AWAITING_APPROVAL}
    )
    assert b.drift(record, [(waiting, v)]) == []


def test_a_block_is_created_replaced_and_removed_by_name(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    t = tools(control, secrets)
    first = 'forbid(principal, action in [AgentCore::Action::"r0___a"], resource == x);'
    second = first.replace("r0___a", "r0___b")
    t.put_block("block_x", first, "kill switch")
    t.put_block("block_x", first, "kill switch")  # same statement: nothing to do
    t.put_block("block_x", second, "kill switch")
    assert len(control.named("create_policy")) == 1
    assert len(control.named("update_policy")) == 1
    t.remove_block("block_x")
    t.remove_block("block_x")
    assert control.policies == {}


def test_blocks_skip_semantic_checks_while_version_permits_keep_them(
    control: ToolControl, secrets: FakeSecrets
) -> None:
    """A kill switch is "Overly Restrictive" by design (Task 10c F54)."""
    t = tools(control, secrets)
    first = 'forbid(principal, action in [AgentCore::Action::"r0___a"], resource == x);'
    t.put_block("block_x", first, "kill switch")
    t.put_block("block_x", first.replace("r0___a", "r0___b"), "kill switch")
    t.put_policy("cordin_dev_x_v1", "permit(principal, action, resource);", "v1", "token-v1")
    modes = {
        (name, kw["name"] if "name" in kw else kw["policyId"]): kw["validationMode"]
        for name, kw in control.calls
        if name in ("create_policy", "update_policy")
    }
    assert [m for (_, who), m in modes.items() if who.startswith("block_x")] == [
        "IGNORE_ALL_FINDINGS",
        "IGNORE_ALL_FINDINGS",
    ]
    assert modes[("create_policy", "cordin_dev_x_v1")] == "FAIL_ON_ANY_FINDINGS"
