"""Web connectors (Task 11b): host rules, the definition versions pin, the Lambda target
the gateway gets, drift and cleanup. The fetch Lambda itself is tested in infra/."""

import json
from typing import Any

import pytest

from cordin.domain.connectors import (
    Connector,
    ConnectorKind,
    ConnectorRevision,
    ConnectorValidationError,
    RevisionStatus,
    schema_sha256,
)
from cordin.domain.drift import DriftClass
from cordin.domain.lifecycle import AgentVersion, DeploymentState, PinnedTool
from cordin.domain.web import MAX_WEB_HOSTS, check_web_hosts, parse_web
from cordin.integrations.agentcore_builder import AgentCoreBuilder
from cordin.integrations.agentcore_tools import AgentCoreTools, ToolBackendError, WebFetch
from tests.unit.test_agentcore_builder import (
    CONFIG,
    FakeBedrock,
    FakeIam,
    FakeLogs,
    deployment,
    noop,
    version,
)
from tests.unit.test_agentcore_tools import (
    NOW,
    TOOLS_CONFIG,
    FakeSecrets,
    ToolControl,
)

FETCH_ARN = "arn:aws:lambda:us-east-1:000000000000:function:cordin-dev-web-fetch"
TARGET = "r0123456789"
HOSTS = ("docs.python.org", "httpbin.org")


class FakeHosts:
    def __init__(self) -> None:
        self.items: dict[str, tuple[str, ...]] = {}
        self.log: list[str] = []

    def put(self, target_name: str, hosts: tuple[str, ...]) -> None:
        self.log.append(f"put {target_name}")
        self.items[target_name] = hosts

    def get(self, target_name: str) -> tuple[str, ...] | None:
        return self.items.get(target_name)

    def delete(self, target_name: str) -> None:
        self.log.append(f"delete {target_name}")
        self.items.pop(target_name, None)


# ----------------------------------------------------------------- hosts and definition


def test_hosts_are_normalised_and_sorted() -> None:
    assert check_web_hosts([" HTTPBIN.org. ", "docs.python.org"]) == HOSTS


@pytest.mark.parametrize(
    ("hosts", "reason"),
    [
        ([], "1 to"),
        ([f"h{n}.org" for n in range(MAX_WEB_HOSTS + 1)], "1 to"),
        (["127.0.0.1"], "not an IP"),
        (["127.1"], "not an IP"),
        (["localhost"], "public host"),
        (["db.internal"], "not a public"),
        (["bucket.s3.amazonaws.com"], "not a public"),
        (["*.example.com"], "valid host"),
        (["example.com/path"], "valid host"),
        (["a.org", "A.org"], "each host once"),
    ],
)
def test_hosts_that_cannot_be_listed_are_refused(hosts: list[str], reason: str) -> None:
    with pytest.raises(ConnectorValidationError, match=reason):
        check_web_hosts(hosts)


def test_the_definition_names_the_hosts_and_hashes_them() -> None:
    parsed = parse_web(list(reversed(HOSTS)))
    body = json.loads(parsed.canonical)
    assert body["hosts"] == list(HOSTS)
    assert body["tool"]["name"] == "fetch"
    assert "docs.python.org, httpbin.org" in body["tool"]["description"]
    assert body["tool"]["inputSchema"]["required"] == ["url"]
    assert parsed.sha256 == schema_sha256(parsed.canonical)
    assert parsed.web_hosts == HOSTS
    assert [o.operation_id for o in parsed.operations] == ["fetch"]
    assert parse_web(["docs.python.org"]).sha256 != parsed.sha256


# ----------------------------------------------------------------- gateway target


def connector() -> Connector:
    return Connector(
        id="con_" + "d" * 24,
        tenant_id="ws-x",
        name="Docs",
        description="",
        auth=None,
        current_revision=0,
        created_by="u",
        created_at=NOW,
        updated_at=NOW,
        kind=ConnectorKind.WEB,
    )


def revision() -> ConnectorRevision:
    parsed = parse_web(list(HOSTS))
    return ConnectorRevision(
        connector_id=connector().id,
        number=1,
        target_name=TARGET,
        schema_sha256=parsed.sha256,
        server_url="",
        operations=parsed.operations,
        status=RevisionStatus.CREATING,
        created_by="u",
        created_at=NOW,
        web_hosts=parsed.web_hosts,
    )


@pytest.fixture
def control() -> ToolControl:
    return ToolControl()


@pytest.fixture
def hosts() -> FakeHosts:
    return FakeHosts()


def tools(control: ToolControl, hosts: FakeHosts | None) -> AgentCoreTools:
    web = None if hosts is None else WebFetch(function_arn=FETCH_ARN, hosts=hosts)
    return AgentCoreTools(
        TOOLS_CONFIG, control=control, secrets=FakeSecrets(), web=web, sleep=lambda _: None
    )


def create(t: AgentCoreTools) -> str:
    return t.create_target(connector(), revision(), parse_web(list(HOSTS)).canonical, None)


def test_a_web_revision_is_a_lambda_target_whose_hosts_are_stored_first(
    control: ToolControl, hosts: FakeHosts
) -> None:
    order: list[str] = []
    real = control.create_gateway_target

    def create_gateway_target(**kw: Any) -> dict[str, Any]:
        order.append("create")
        return real(**kw)

    control.create_gateway_target = create_gateway_target  # type: ignore[method-assign]
    hosts.log = order

    create(tools(control, hosts))

    assert order == [f"put {TARGET}", "create"]
    [made] = control.named("create_gateway_target")
    lambda_ = made["targetConfiguration"]["mcp"]["lambda"]
    assert lambda_["lambdaArn"] == FETCH_ARN
    [tool] = lambda_["toolSchema"]["inlinePayload"]
    assert tool["name"] == "fetch"
    assert made["credentialProviderConfigurations"] == [
        {"credentialProviderType": "GATEWAY_IAM_ROLE"}
    ]
    assert hosts.items[TARGET] == HOSTS


def test_without_the_fetch_function_a_web_target_is_refused(control: ToolControl) -> None:
    t = tools(control, None)
    assert t.web_available is False
    with pytest.raises(ToolBackendError, match="not configured"):
        create(t)
    assert control.named("create_gateway_target") == []


def test_deleting_the_target_removes_its_hosts(control: ToolControl, hosts: FakeHosts) -> None:
    t = tools(control, hosts)
    create(t)
    t.delete_target(TARGET)
    t.delete_target(TARGET)  # safe to repeat
    assert control.targets == {}
    assert hosts.items == {}


# ----------------------------------------------------------------- drift


def built(control: ToolControl, hosts: FakeHosts) -> tuple[Any, Any, Any, AgentVersion]:
    t = tools(control, hosts)
    target_id = create(t)
    parsed = parse_web(list(HOSTS))
    pinned = PinnedTool(
        connector_id=connector().id,
        revision=1,
        target_name=TARGET,
        target_id=target_id,
        schema_sha256=parsed.sha256,
        operations=["fetch"],
    )
    v = version().model_copy(update={"tools": [pinned]})
    b = AgentCoreBuilder(
        CONFIG,
        control=control,
        iam=FakeIam(),
        logs=FakeLogs(),
        bedrock=FakeBedrock(),
        tools=t,
        sleep=lambda _: None,
    )
    manifest, record = b.build(deployment(), v, None, frozenset(), noop)
    live = deployment(manifest=manifest, endpoint="slot_a")
    live = live.model_copy(
        update={"manifest": b.promote(live, record, noop), "state": DeploymentState.LIVE}
    )
    return b, record, live, v


def test_a_web_tool_gets_an_exact_selector_and_no_drift(
    control: ToolControl, hosts: FakeHosts
) -> None:
    b, record, live, v = built(control, hosts)
    stored = control.harness_versions[(record.harness_id, live.manifest.harness_version)]
    assert stored["allowedTools"] == [f"@tools/{TARGET}___fetch"]
    assert b.drift(record, [(live, v)]) == []


@pytest.mark.parametrize("change", ["hosts", "description", "function", "gone"])
def test_a_changed_web_target_is_drift(control: ToolControl, hosts: FakeHosts, change: str) -> None:
    b, record, live, v = built(control, hosts)
    target = control.targets[v.tools[0].target_id]
    lambda_ = target["targetConfiguration"]["mcp"]["lambda"]
    if change == "hosts":
        hosts.items[TARGET] = (*HOSTS, "evil.example.org")
    elif change == "description":
        lambda_["toolSchema"]["inlinePayload"][0]["description"] = "Read anything"
    elif change == "function":
        lambda_["lambdaArn"] = FETCH_ARN + "-other"
    else:
        hosts.items.clear()

    [finding] = b.drift(record, [(live, v)])

    assert finding.drift_class is DriftClass.OUT_OF_BAND
    assert finding.resource == f"target {TARGET} schema"
