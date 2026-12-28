"""Connectors over the API (Task 10): ownership, revisions and pinning, retention,
keys that never come back, and deletion (ADR-0004a, ADR-0005)."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.domain.connectors import (
    MAX_CONNECTORS_PER_WORKSPACE,
    Connector,
    ConnectorRevision,
    RevisionStatus,
    new_connector_id,
    new_target_name,
)
from cordin.repositories.connectors import ConnectorLimitError, ConnectorRepository
from tests.conftest import make_auth_app
from tests.db.test_publishing_api import audit, new_agent, pointer, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import TABLE, LocalDynamo
from tests.support.tools import FakeTools, connector_payload, openapi_doc

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

KEY = "sk-test-not-a-real-key-12345"


@pytest.fixture
def owner(auth_app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(auth_app, cognito)


@pytest.fixture
def tools(auth_app: FastAPI) -> FakeTools:
    backend: FakeTools = auth_app.state.connectors._backend
    return backend


Join = Callable[[str], SignedIn]


@pytest.fixture
def join(owner: SignedIn, auth_app: FastAPI, cognito: FakeCognito) -> Join:
    def add(role: str) -> SignedIn:
        return invite_and_join(owner, auth_app, cognito, role)

    return add


def url(who: SignedIn, suffix: str = "") -> str:
    return f"/v1/workspaces/{who.tenant_id}/connectors{suffix}"


def create(
    who: SignedIn, operations: tuple[str, ...] = ("getAnything",), **kw: Any
) -> dict[str, Any]:
    resp = who.client.post(url(who), json=connector_payload(operations, **kw))
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def revise(who: SignedIn, connector_id: str, operations: tuple[str, ...]) -> dict[str, Any]:
    resp = who.client.post(
        url(who, f"/{connector_id}/revisions"), json={"openapi": openapi_doc(operations)}
    )
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def tool_agent(who: SignedIn, connector_id: str, operations: list[str]) -> str:
    return new_agent(who, tools=[{"connector_id": connector_id, "operations": operations}])


def test_a_server_that_now_resolves_privately_cannot_be_published(
    owner: SignedIn, auth_app: FastAPI
) -> None:
    connector_id = create(owner)["id"]
    agent_id = tool_agent(owner, connector_id, ["getAnything"])
    snapshot(owner, agent_id)
    auth_app.state.connectors._resolve = lambda host: ["10.0.0.5"]
    refused = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "invalid_connector")
    assert "non-public" in refused.json()["error"]["message"]
    assert pointer(owner, agent_id) == (None, None, None)


# ----------------------------------------------------------------- create and read


def test_an_owner_creates_a_connector_and_the_key_never_comes_back(
    owner: SignedIn, tools: FakeTools
) -> None:
    body = create(owner, ("getAnything", "listItems"))

    assert KEY not in str(body)
    assert body["has_key"] is True
    assert body["auth"] == {"location": "header", "parameter_name": "X-API-Key", "prefix": None}
    assert body["current_revision"] == 1
    [rev] = body["revisions"]
    assert rev["status"] == "ready"
    assert [o["operation_id"] for o in rev["operations"]] == ["getAnything", "listItems"]
    assert rev["server_url"] == "https://api.example.com/v1"
    assert tools.keys[(owner.tenant_id, body["id"])] == KEY
    assert list(tools.targets) == [rev["target_name"]]
    listed = owner.client.get(url(owner)).json()["items"]
    assert [c["id"] for c in listed] == [body["id"]]
    assert KEY not in owner.client.get(url(owner, f"/{body['id']}")).text
    entry = next(e for e in audit(owner) if e["action"] == "connector.created")
    assert entry["target"] == body["id"]
    assert KEY not in str(audit(owner))


def test_an_api_without_a_key_needs_no_auth(owner: SignedIn, tools: FakeTools) -> None:
    body = create(owner, key=False)
    assert (body["has_key"], body["auth"]) == (False, None)
    assert tools.keys == {}


def test_builders_read_connectors_and_viewers_do_not(owner: SignedIn, join: Join) -> None:
    connector_id = create(owner)["id"]
    builder, viewer = join("builder"), join("viewer")

    assert builder.client.get(url(owner)).status_code == 200
    assert builder.client.get(url(owner, f"/{connector_id}")).status_code == 200
    for attempt in (
        builder.client.post(url(owner), json=connector_payload()),
        builder.client.post(
            url(owner, f"/{connector_id}/revisions"), json={"openapi": openapi_doc()}
        ),
        builder.client.put(url(owner, f"/{connector_id}/key"), json={"api_key": "x"}),
        builder.client.delete(url(owner, f"/{connector_id}")),
        viewer.client.get(url(owner)),
        viewer.client.get(url(owner, f"/{connector_id}")),
    ):
        assert attempt.status_code == 403, attempt.text


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"openapi": {"openapi": "2.0"}}, "invalid_connector"),
        ({"openapi": openapi_doc(server="http://api.example.com")}, "invalid_connector"),
        ({"openapi": openapi_doc(server="https://metadata.internal")}, "invalid_connector"),
        ({"api_key": None}, "invalid_connector"),
        ({"auth": None}, "invalid_connector"),
        ({"auth": {"location": "header", "parameter_name": "Host"}}, "invalid_connector"),
        ({"auth": {"location": "body", "parameter_name": "x"}}, "validation_error"),
    ],
)
def test_invalid_connectors_are_refused(
    owner: SignedIn, tools: FakeTools, change: dict[str, Any], code: str
) -> None:
    resp = owner.client.post(url(owner), json={**connector_payload(), **change})
    assert resp.json()["error"]["code"] == code, resp.text
    assert KEY not in resp.text
    assert owner.client.get(url(owner)).json()["items"] == []
    assert tools.targets == {}


def test_a_workspace_has_at_most_five_connectors(owner: SignedIn) -> None:
    for i in range(MAX_CONNECTORS_PER_WORKSPACE):
        create(owner, name=f"API {i}", key=False)
    resp = owner.client.post(url(owner), json=connector_payload(key=False))
    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "limit_reached")


def test_the_limit_holds_under_concurrent_creates(dynamodb_local: LocalDynamo) -> None:
    repo = ConnectorRepository(dynamodb_local.client, TABLE, clock=lambda: datetime.now(UTC))
    tenant = f"t-{new_connector_id()}"
    results: list[str] = []

    def attempt() -> None:
        now = datetime.now(UTC)
        c = Connector(new_connector_id(), tenant, "x", "", None, 0, "u", now, now)
        r = ConnectorRevision(
            c.id, 1, new_target_name(), "0" * 64, "https://a.example.com", (),
            RevisionStatus.CREATING, "u", now,
        )  # fmt: skip
        try:
            repo.create(c, r, "{}", actor="u")
            results.append("ok")
        except ConnectorLimitError:
            results.append("limit")

    threads = [threading.Thread(target=attempt) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == MAX_CONNECTORS_PER_WORKSPACE
    assert len(repo.list(tenant)) == MAX_CONNECTORS_PER_WORKSPACE


def test_a_gateway_failure_leaves_a_failed_revision(owner: SignedIn, tools: FakeTools) -> None:
    tools.fail_with = "Unsupported schema construct at /paths"
    resp = owner.client.post(url(owner), json=connector_payload())

    assert (resp.status_code, resp.json()["error"]["code"]) == (502, "connector_build_failed")
    assert "Unsupported schema construct" in resp.json()["error"]["message"]
    [listed] = owner.client.get(url(owner)).json()["items"]
    detail = owner.client.get(url(owner, f"/{listed['id']}")).json()
    assert detail["current_revision"] == 0
    assert [r["status"] for r in detail["revisions"]] == ["failed"]


# ----------------------------------------------------------------- revisions and keys


def test_a_new_schema_is_a_new_target_and_unused_old_ones_go(
    owner: SignedIn, tools: FakeTools
) -> None:
    first = create(owner)
    old_target = first["revisions"][0]["target_name"]

    second = revise(owner, first["id"], ("getAnything", "createItem"))

    assert second["current_revision"] == 2
    [rev] = second["revisions"]  # revision 1 was not in use, so it was pruned
    assert rev["number"] == 2
    assert rev["target_name"] != old_target
    assert tools.deleted_targets == [old_target]
    assert list(tools.targets) == [rev["target_name"]]
    assert any(e["action"] == "connector.revised" for e in audit(owner))


def test_a_new_key_reaches_every_revision_and_is_audited(owner: SignedIn, tools: FakeTools) -> None:
    connector_id = create(owner)["id"]
    resp = owner.client.put(url(owner, f"/{connector_id}/key"), json={"api_key": "sk-new"})

    assert resp.status_code == 200, resp.text
    assert "sk-new" not in resp.text
    assert tools.keys[(owner.tenant_id, connector_id)] == "sk-new"
    assert len(tools.targets) == 1  # no new revision
    assert any(e["action"] == "connector.key_changed" for e in audit(owner))


def test_a_connector_without_a_key_cannot_get_one_later(owner: SignedIn) -> None:
    connector_id = create(owner, key=False)["id"]
    resp = owner.client.put(url(owner, f"/{connector_id}/key"), json={"api_key": "sk-new"})
    assert resp.json()["error"]["code"] == "invalid_connector"


# ----------------------------------------------------------------- tools in agents


def test_drafts_may_list_only_existing_connectors_and_operations(owner: SignedIn) -> None:
    connector_id = create(owner, ("getAnything",))["id"]
    for tools_field in (
        [{"connector_id": new_connector_id(), "operations": ["getAnything"]}],
        [{"connector_id": connector_id, "operations": ["deleteEverything"]}],
    ):
        resp = owner.client.post("/v1/agents", json=spec_payload(tools=tools_field))
        assert (resp.status_code, resp.json()["error"]["code"]) == (422, "invalid_tools")

    ok = owner.client.post(
        "/v1/agents",
        json=spec_payload(tools=[{"connector_id": connector_id, "operations": ["getAnything"]}]),
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["tools"] == [{"connector_id": connector_id, "operations": ["getAnything"]}]


def test_a_version_pins_the_current_revision(owner: SignedIn) -> None:
    connector = create(owner, ("getAnything", "listItems"))
    agent_id = tool_agent(owner, connector["id"], ["listItems", "getAnything"])

    version = snapshot(owner, agent_id)
    revise(owner, connector["id"], ("getAnything", "listItems", "createItem"))

    [pinned] = version["tools"]
    rev = connector["revisions"][0]
    assert pinned["connector_id"] == connector["id"]
    assert (pinned["revision"], pinned["target_name"]) == (1, rev["target_name"])
    assert pinned["schema_sha256"] == rev["schema_sha256"]
    assert pinned["operations"] == ["getAnything", "listItems"]
    again = owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()
    assert again["tools"] == version["tools"]  # unchanged by the new revision


def test_revisions_stay_while_a_retained_deployment_uses_them(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector_id = create(owner)["id"]
    agent_id = tool_agent(owner, connector_id, ["getAnything"])
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)  # v1 live, pins revision 1

    revise(owner, connector_id, ("getAnything",))  # revision 2; 1 is in use
    snapshot(owner, agent_id)
    publish(owner, agent_id, 2)  # v2 live (revision 2), v1 previous (revision 1)
    detail = owner.client.get(url(owner, f"/{connector_id}")).json()
    assert [r["number"] for r in detail["revisions"]] == [2, 1]

    snapshot(owner, agent_id)
    publish(owner, agent_id, 3)  # v3 live, v2 previous: v1 retired
    revise(owner, connector_id, ("getAnything",))  # revision 3; prunes revision 1

    detail = owner.client.get(url(owner, f"/{connector_id}")).json()
    assert [r["number"] for r in detail["revisions"]] == [3, 2]
    v1 = owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()
    assert v1["status"] == "archived"
    resp = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "version_archived")
    assert owner.client.get(f"/v1/agents/{agent_id}/versions/2").json()["status"] == "active"


def test_a_version_cannot_pin_a_revision_that_was_replaced_meanwhile(
    owner: SignedIn, auth_app: FastAPI
) -> None:
    """The pin and the check that the revision is still current are one transaction."""
    connector_id = create(owner)["id"]
    agent_id = tool_agent(owner, connector_id, ["getAnything"])
    service = auth_app.state.connectors
    real_pin = service.pin

    def pin_then_revise(tenant_id: str, refs: Any) -> Any:
        pinned = real_pin(tenant_id, refs)
        revise(owner, connector_id, ("getAnything",))
        return pinned

    service.pin = pin_then_revise
    try:
        resp = owner.client.post(f"/v1/agents/{agent_id}/versions", headers={"If-Match": '"1"'})
    finally:
        service.pin = real_pin
    assert resp.status_code == 409, resp.text
    assert owner.client.get(f"/v1/agents/{agent_id}/versions").json()["items"] == []


# ----------------------------------------------------------------- deletion


def test_a_connector_in_use_cannot_be_deleted(owner: SignedIn, tools: FakeTools) -> None:
    connector_id = create(owner)["id"]
    agent_id = tool_agent(owner, connector_id, ["getAnything"])
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)

    resp = owner.client.delete(url(owner, f"/{connector_id}"))

    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "connector_in_use")
    assert agent_id in resp.json()["error"]["message"]
    assert len(tools.targets) == 1

    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204
    assert owner.client.delete(url(owner, f"/{connector_id}")).status_code == 204


def test_deleting_removes_everything_and_frees_the_slot(owner: SignedIn, tools: FakeTools) -> None:
    ids = [create(owner, name=f"API {i}")["id"] for i in range(MAX_CONNECTORS_PER_WORKSPACE)]
    agent_id = tool_agent(owner, ids[0], ["getAnything"])
    snapshot(owner, agent_id)  # a version, never published: not in use

    assert owner.client.delete(url(owner, f"/{ids[0]}")).status_code == 204

    assert owner.client.get(url(owner, f"/{ids[0]}")).status_code == 404
    assert (owner.tenant_id, ids[0]) not in tools.keys
    assert len(tools.targets) == MAX_CONNECTORS_PER_WORKSPACE - 1
    assert owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()["status"] == "archived"
    create(owner, name="replacement")  # the count went down
    assert any(e["action"] == "connector.deleted" for e in audit(owner))
    assert owner.client.delete(url(owner, f"/{ids[0]}")).status_code == 404


def test_an_interrupted_deletion_finishes_when_repeated(
    owner: SignedIn, tools: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector_id = create(owner)["id"]

    def broken(name: str) -> None:
        raise RuntimeError("network")

    monkeypatch.setattr(tools, "delete_target", broken)
    with pytest.raises(RuntimeError, match="network"):  # the test client re-raises it
        owner.client.delete(url(owner, f"/{connector_id}"))
    detail = owner.client.get(url(owner, f"/{connector_id}")).json()
    assert detail["deleting"] is True
    revised = owner.client.post(
        url(owner, f"/{connector_id}/revisions"), json={"openapi": openapi_doc()}
    )
    assert revised.status_code == 409
    monkeypatch.undo()

    assert owner.client.delete(url(owner, f"/{connector_id}")).status_code == 204
    assert tools.targets == {}


# ----------------------------------------------------------------- without a gateway


@pytest.fixture
def no_gateway_app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> FastAPI:
    return make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito, tools=None)


def test_without_a_gateway_connectors_and_tools_are_unavailable(
    no_gateway_app: FastAPI, cognito: FakeCognito
) -> None:
    who = sign_in(no_gateway_app, cognito)
    resp = who.client.post(url(who), json=connector_payload())
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "connectors_unavailable")
    tools_field = [{"connector_id": new_connector_id(), "operations": ["x"]}]
    resp = who.client.post("/v1/agents", json=spec_payload(tools=tools_field))
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "connectors_unavailable")
    assert pointer(who, new_agent(who)) == (None, None, None)


# ----------------------------------------------------------------- web connectors (11b)


def web_payload(*hosts: str, name: str = "Docs") -> dict[str, Any]:
    return {"name": name, "web_hosts": list(hosts or ("docs.python.org",))}


def create_web(who: SignedIn, *hosts: str) -> dict[str, Any]:
    resp = who.client.post(url(who), json=web_payload(*hosts))
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def test_an_owner_creates_a_web_connector_with_one_fetch_operation(
    owner: SignedIn, tools: FakeTools
) -> None:
    body = create_web(owner, "HTTPBIN.org", "docs.python.org")

    assert (body["kind"], body["has_key"], body["auth"]) == ("web", False, None)
    [rev] = body["revisions"]
    assert rev["web_hosts"] == ["docs.python.org", "httpbin.org"]
    assert rev["server_url"] == ""
    assert [o["operation_id"] for o in rev["operations"]] == ["fetch"]
    assert rev["warnings"] == []
    assert tools.keys == {}
    entry = next(e for e in audit(owner) if e["action"] == "connector.created")
    assert entry["details"]["server"] == "docs.python.org,httpbin.org"
    assert entry["details"]["kind"] == "web"


@pytest.mark.parametrize(
    "change",
    [
        {"web_hosts": ["127.0.0.1"]},
        {"web_hosts": ["localhost"]},
        {"web_hosts": ["x.amazonaws.com"]},
        {"web_hosts": ["a.org", "a.org"]},
        {"openapi": openapi_doc()},  # both kinds at once
        {"web_hosts": None},  # neither
        {"auth": {"location": "header", "parameter_name": "X-API-Key"}, "api_key": "k"},
    ],
)
def test_invalid_web_connectors_are_refused(
    owner: SignedIn, tools: FakeTools, change: dict[str, Any]
) -> None:
    resp = owner.client.post(url(owner), json={**web_payload(), **change})
    assert resp.status_code in (400, 422), resp.text
    assert owner.client.get(url(owner)).json()["items"] == []
    assert tools.targets == {}


def test_a_web_connector_without_the_fetch_function_is_refused_before_anything_is_kept(
    owner: SignedIn, tools: FakeTools
) -> None:
    tools.web_available = False
    resp = owner.client.post(url(owner), json=web_payload())
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "web_connectors_unavailable")
    assert owner.client.get(url(owner)).json()["items"] == []


def test_new_hosts_are_a_new_revision_and_the_kind_cannot_change(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector_id = create_web(owner)["id"]
    revisions = url(owner, f"/{connector_id}/revisions")

    refused = owner.client.post(revisions, json={"openapi": openapi_doc()})
    assert refused.json()["error"]["code"] == "invalid_connector"
    assert "web_hosts" in refused.json()["error"]["message"]

    resp = owner.client.post(revisions, json={"web_hosts": ["httpbin.org"]})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["current_revision"] == 2
    assert body["revisions"][0]["web_hosts"] == ["httpbin.org"]

    other = create(owner, key=False, name="API")["id"]
    refused = owner.client.post(url(owner, f"/{other}/revisions"), json={"web_hosts": ["a.org"]})
    assert "openapi" in refused.json()["error"]["message"]


def test_an_agent_pins_a_web_connector_and_deleting_it_is_refused_while_live(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector = create_web(owner)
    agent_id = tool_agent(owner, connector["id"], ["fetch"])
    version = snapshot(owner, agent_id)
    [pinned] = version["tools"]
    assert pinned["operations"] == ["fetch"]
    assert pinned["schema_sha256"] == connector["revisions"][0]["schema_sha256"]
    publish(owner, agent_id, 1)

    refused = owner.client.delete(url(owner, f"/{connector['id']}"))
    assert refused.json()["error"]["code"] == "connector_in_use"
    assert list(tools.targets) == [pinned["target_name"]]
