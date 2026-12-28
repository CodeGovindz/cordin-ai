"""Catalog connectors over the API (Task 10b): owners turn them on, versions pin them,
turning off is refused while in use, and API keys cannot run agents that use them."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.catalog import GITHUB
from tests.conftest import make_auth_app
from tests.db.test_invoke_harness import FakeHarnessRunner, FakeMachineTokens
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import audit, new_agent, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo
from tests.support.tools import PORTAL_URL, FakeUserTools

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

GITHUB_TOOLS = [{"catalog": "github", "operations": ["getAuthenticatedUser"]}]


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> FastAPI:
    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=lambda target, token: FakeHarnessRunner(target, token, []),
        machine_tokens=FakeMachineTokens(),
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


Join = Callable[[str], SignedIn]


@pytest.fixture
def join(owner: SignedIn, app: FastAPI, cognito: FakeCognito) -> Join:
    def add(role: str) -> SignedIn:
        return invite_and_join(owner, app, cognito, role)

    return add


def url(who: SignedIn, suffix: str = "") -> str:
    return f"/v1/workspaces/{who.tenant_id}/catalog{suffix}"


def enable(who: SignedIn) -> dict[str, Any]:
    resp = who.client.put(url(who, "/github"))
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def github_agent(who: SignedIn) -> str:
    return new_agent(who, tools=GITHUB_TOOLS)


# ----------------------------------------------------------------- the catalog


def test_the_catalog_lists_github_with_the_portal(owner: SignedIn) -> None:
    body = owner.client.get(url(owner)).json()

    assert body["portal_url"] == PORTAL_URL
    [github] = body["items"]
    assert (github["id"], github["enabled"], github["available"]) == ("github", False, True)
    assert github["scopes"] == ["read:user"]
    assert {o["operation_id"] for o in github["operations"]} == {
        "getAuthenticatedUser",
        "listMyRepositories",
        "listRepositoryIssues",
        "getIssue",
    }
    assert all(o["method"] == "GET" for o in github["operations"])  # read-only (choice 1 a)


def test_test_cases_cannot_run_with_per_user_connectors(owner: SignedIn) -> None:
    """No member is signed in during the build, so publishing is refused (Task 14)."""
    enable(owner)
    agent_id = github_agent(owner)
    cases = [{"name": "c", "message": "hi", "contains": ["x"]}]
    owner.client.put(f"/v1/agents/{agent_id}/test-cases", json={"cases": cases})
    snapshot(owner, agent_id)
    refused = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "test_cases_need_member")


def test_owners_turn_it_on_and_it_is_audited(owner: SignedIn, app: FastAPI) -> None:
    body = enable(owner)
    again = enable(owner)  # idempotent

    assert (body["enabled"], body["enabled_by"]) == (True, owner.sub)
    assert again["enabled_at"] == body["enabled_at"]
    backend: FakeUserTools = app.state.catalog._backend
    assert backend.targets == {"githubv2": "U000000000"}
    assert [e["action"] for e in audit(owner)].count("catalog.enabled") == 1


def test_only_owners_turn_it_on_or_off(owner: SignedIn, join: Join) -> None:
    builder, viewer = join("builder"), join("viewer")
    assert builder.client.get(url(owner)).status_code == 200
    for attempt in (
        builder.client.put(url(owner, "/github")),
        builder.client.delete(url(owner, "/github")),
        viewer.client.get(url(owner)),
    ):
        assert attempt.status_code == 403, attempt.text


def test_unknown_or_unavailable_connectors(owner: SignedIn, app: FastAPI) -> None:
    assert owner.client.put(url(owner, "/gitlab")).status_code == 404
    backend: FakeUserTools = app.state.catalog._backend
    backend.connectors.clear()  # no GitHub OAuth app in this stage
    resp = owner.client.put(url(owner, "/github"))
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "catalog_unavailable")
    assert owner.client.get(url(owner)).json()["items"][0]["available"] is False


def test_a_gateway_refusal_is_reported(owner: SignedIn, app: FastAPI) -> None:
    backend: FakeUserTools = app.state.catalog._backend
    backend.fail_with = "Invalid OAuth configuration"
    resp = owner.client.put(url(owner, "/github"))
    assert (resp.status_code, resp.json()["error"]["code"]) == (502, "connector_build_failed")
    assert owner.client.get(url(owner)).json()["items"][0]["enabled"] is False


# ----------------------------------------------------------------- agents and versions


def test_agents_may_use_it_only_once_it_is_on(owner: SignedIn) -> None:
    resp = owner.client.post("/v1/agents", json=spec_payload(tools=GITHUB_TOOLS))
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "invalid_tools")
    enable(owner)
    bad = [{"catalog": "github", "operations": ["deleteRepository"]}]
    resp = owner.client.post("/v1/agents", json=spec_payload(tools=bad))
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "invalid_tools")
    ok = owner.client.post("/v1/agents", json=spec_payload(tools=GITHUB_TOOLS))
    assert ok.status_code == 201, ok.text
    assert ok.json()["tools"] == GITHUB_TOOLS


@pytest.mark.parametrize(
    "tools",
    [
        [{"catalog": "github", "connector_id": "con_" + "0" * 24, "operations": ["x"]}],
        [{"operations": ["x"]}],
        [{"catalog": "GitHub!", "operations": ["x"]}],
        GITHUB_TOOLS * 2,
    ],
)
def test_malformed_tool_references(owner: SignedIn, tools: list[dict[str, Any]]) -> None:
    resp = owner.client.post("/v1/agents", json=spec_payload(tools=tools))
    assert resp.status_code == 422


def test_a_version_pins_the_catalog_version(owner: SignedIn) -> None:
    enable(owner)
    agent_id = github_agent(owner)

    version = snapshot(owner, agent_id)

    [pinned] = version["tools"]
    assert pinned == {
        "gateway": "user",
        "connector_id": "github",
        "revision": GITHUB.version,
        "target_name": "githubv2",
        "target_id": "U000000000",
        "schema_sha256": GITHUB.schema_sha256,
        "operations": ["getAuthenticatedUser"],
        "knowledge": False,
    }


def test_turning_off_is_refused_while_in_use(owner: SignedIn) -> None:
    enable(owner)
    agent_id = github_agent(owner)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)

    resp = owner.client.delete(url(owner, "/github"))

    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "connector_in_use")
    assert agent_id in resp.json()["error"]["message"]
    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204
    assert owner.client.delete(url(owner, "/github")).status_code == 204
    assert owner.client.get(url(owner)).json()["items"][0]["enabled"] is False
    assert "catalog.disabled" in [e["action"] for e in audit(owner)]


def test_turning_off_archives_unpublished_versions(owner: SignedIn) -> None:
    enable(owner)
    agent_id = github_agent(owner)
    snapshot(owner, agent_id)

    assert owner.client.delete(url(owner, "/github")).status_code == 204

    assert owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()["status"] == "archived"
    enable(owner)  # back on: the archived version stays archived
    resp = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert resp.json()["error"]["code"] == "version_archived"


def test_turning_off_fails_if_a_version_pinned_it_meanwhile(owner: SignedIn, app: FastAPI) -> None:
    """The pin count on the enablement closes the gap between the in-use check and the
    delete: a version created in between makes the disable fail, not leak."""
    enable(owner)
    agent_id = github_agent(owner)
    service = app.state.catalog
    repo = service._repo
    real_pins = repo.pins

    def pins_then_pin(tenant_id: str, catalog_id: str) -> Any:
        found = real_pins(tenant_id, catalog_id)
        snapshot(owner, agent_id)  # a version pins GitHub after the check read the pins
        return found

    repo.pins = pins_then_pin
    try:
        resp = owner.client.delete(url(owner, "/github"))
    finally:
        repo.pins = real_pins
    assert resp.status_code == 409, resp.text
    assert owner.client.get(url(owner)).json()["items"][0]["enabled"] is True
    assert owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()["status"] == "active"


def test_a_version_cannot_pin_it_once_it_is_off(owner: SignedIn, app: FastAPI) -> None:
    enable(owner)
    agent_id = github_agent(owner)
    service = app.state.catalog
    real_pin = service.pin

    def pin_then_disable(tenant_id: str, refs: Any) -> Any:
        pinned = real_pin(tenant_id, refs)
        assert owner.client.delete(url(owner, "/github")).status_code == 204
        return pinned

    service.pin = pin_then_disable
    try:
        resp = owner.client.post(f"/v1/agents/{agent_id}/versions", headers={"If-Match": '"1"'})
    finally:
        service.pin = real_pin
    assert resp.status_code == 409, resp.text
    assert owner.client.get(f"/v1/agents/{agent_id}/versions").json()["items"] == []


# ----------------------------------------------------------------- running


def test_api_keys_cannot_run_agents_with_per_user_tools(owner: SignedIn, app: FastAPI) -> None:
    enable(owner)
    agent_id = github_agent(owner)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)
    key = owner.client.post(
        f"/v1/workspaces/{owner.tenant_id}/api-keys",
        json={"name": "bot", "agent_ids": [agent_id]},
    ).json()["key"]

    with TestClient(app) as bare:
        resp = bare.post(
            f"/v1/agents/{agent_id}/invoke",
            json={"message": "hi"},
            headers={"Authorization": f"Bearer {key}"},
        )
    member = owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"})

    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "user_tools_need_a_member")
    assert member.status_code == 200, member.text
    usage = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/usage").json()
    assert usage["workspace"]["runs"] == 1  # the refused run reserved nothing


def test_the_builder_is_told_when_retained_versions_use_per_user_tools(
    owner: SignedIn, app: FastAPI
) -> None:
    enable(owner)
    agent_id = github_agent(owner)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)
    owner.client.put(
        f"/v1/agents/{agent_id}", json=spec_payload(), headers={"If-Match": '"1"'}
    )  # v2 without tools
    snapshot(owner, agent_id, revision=2)
    publish(owner, agent_id, 2)

    builder: FakeBuilder = app.state.publishing.builder
    assert builder.retained_user_tools == [False, True]  # v1 was live while v2 built


# ----------------------------------------------------------------- without the gateway


def test_without_the_per_user_gateway_the_catalog_is_unavailable(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> None:
    app = make_auth_app(settings, bedrock_stub[0], dynamodb_local, cognito, user_tools=None)
    who = sign_in(app, cognito)
    body = who.client.get(url(who)).json()
    assert body["portal_url"] is None
    assert body["items"][0]["available"] is False
    resp = who.client.put(url(who, "/github"))
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "catalog_unavailable")
    resp = who.client.post("/v1/agents", json=spec_payload(tools=GITHUB_TOOLS))
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "catalog_unavailable")
