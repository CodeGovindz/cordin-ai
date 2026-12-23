"""The connector kill switch and response-schema warnings (Task 10c)."""

from typing import Any

import pytest
from fastapi import FastAPI

from cordin.domain.compiler import block_policy_name
from tests.db.test_connectors_api import create, revise, url
from tests.db.test_publishing_api import audit, new_agent, publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.tools import FakeTools, openapi_doc


@pytest.fixture
def owner(auth_app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(auth_app, cognito)


@pytest.fixture
def tools(auth_app: FastAPI) -> FakeTools:
    backend: FakeTools = auth_app.state.connectors._backend
    return backend


def block(who: SignedIn, connector_id: str, **body: Any) -> Any:
    return who.client.put(url(who, f"/{connector_id}/block"), json=body)


def test_blocking_one_operation_forbids_it_in_every_revision(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector = create(owner, ("getAnything", "listItems"))
    agent_id = new_agent(
        owner, tools=[{"connector_id": connector["id"], "operations": ["getAnything"]}]
    )
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)  # keeps revision 1
    second = revise(owner, connector["id"], ("getAnything", "listItems"))
    targets = [r["target_name"] for r in second["revisions"]]
    assert len(targets) == 2

    resp = block(owner, connector["id"], operations=["getAnything"])

    assert resp.status_code == 200, resp.text
    assert (resp.json()["blocked_all"], resp.json()["blocked_operations"]) == (
        False,
        ["getAnything"],
    )
    statement = tools.blocks[block_policy_name(connector["id"])]
    assert statement.startswith("forbid(")
    for target in targets:
        assert f'"{target}___getAnything"' in statement
        assert f"{target}___listItems" not in statement
    entry = next(e for e in audit(owner) if e["action"] == "connector.blocked")
    assert entry["details"] == {"all": False, "operations": "getAnything"}


def test_blocking_everything_covers_later_revisions(owner: SignedIn, tools: FakeTools) -> None:
    connector = create(owner, ("getAnything",))
    agent_id = new_agent(
        owner, tools=[{"connector_id": connector["id"], "operations": ["getAnything"]}]
    )
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)
    assert block(owner, connector["id"]).json()["blocked_all"] is True

    later = revise(owner, connector["id"], ("getAnything", "newOperation"))

    statement = tools.blocks[block_policy_name(connector["id"])]
    newest = later["revisions"][0]["target_name"]
    assert f'"{newest}___newOperation"' in statement


def test_pruned_revisions_leave_the_block_before_their_targets_go(
    owner: SignedIn, tools: FakeTools
) -> None:
    """FakeTools refuses to delete a target a block still names."""
    connector = create(owner, ("getAnything",))
    old = connector["revisions"][0]["target_name"]
    block(owner, connector["id"])
    revise(owner, connector["id"], ("getAnything",))  # revision 1 is unused: pruned

    assert old in tools.deleted_targets
    assert old not in tools.blocks[block_policy_name(connector["id"])]


def test_unblocking_removes_the_policy(owner: SignedIn, tools: FakeTools) -> None:
    connector = create(owner)
    block(owner, connector["id"])
    resp = owner.client.delete(url(owner, f"/{connector['id']}/block"))
    assert resp.status_code == 200, resp.text
    assert (resp.json()["blocked_all"], resp.json()["blocked_operations"]) == (False, [])
    assert tools.blocks == {}
    assert "connector.unblocked" in [e["action"] for e in audit(owner)]


def test_deleting_a_blocked_connector_removes_its_block_first(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector = create(owner)
    block(owner, connector["id"])
    assert owner.client.delete(url(owner, f"/{connector['id']}")).status_code == 204
    assert tools.blocks == {}
    assert tools.targets == {}


@pytest.mark.parametrize(
    "body", [{"operations": []}, {"operations": ["noSuchOperation"]}, {"operations": ["a"] * 21}]
)
def test_bad_blocks_are_refused(owner: SignedIn, tools: FakeTools, body: dict[str, Any]) -> None:
    connector = create(owner)
    assert block(owner, connector["id"], **body).status_code in (400, 422)
    assert tools.blocks == {}


def test_only_owners_use_the_kill_switch(
    owner: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    connector = create(owner)
    builder = invite_and_join(owner, auth_app, cognito, "builder")
    assert builder.client.put(url(owner, f"/{connector['id']}/block"), json={}).status_code == 403
    assert builder.client.delete(url(owner, f"/{connector['id']}/block")).status_code == 403


def test_a_gateway_refusal_leaves_the_connector_unblocked(
    owner: SignedIn, tools: FakeTools, auth_app: FastAPI
) -> None:
    connector = create(owner)
    tools.fail_with = "Policy validation failed"
    resp = block(owner, connector["id"])
    assert (resp.status_code, resp.json()["error"]["code"]) == (502, "connector_build_failed")
    detail = owner.client.get(url(owner, f"/{connector['id']}")).json()
    assert detail["blocked_all"] is False


def test_operations_without_a_response_schema_carry_a_warning(owner: SignedIn) -> None:
    doc = openapi_doc(("getAnything", "listItems"))
    doc["paths"]["/op0"]["get"]["responses"] = {
        "200": {
            "description": "ok",
            "content": {
                "application/json": {"schema": {"type": "object", "properties": {"id": {}}}}
            },
        }
    }
    resp = owner.client.post(url(owner), json={"name": "x", "openapi": doc})
    assert resp.status_code == 201, resp.text
    [revision] = resp.json()["revisions"]
    trimmed = {o["operation_id"]: o["trimmed"] for o in revision["operations"]}
    assert trimmed == {"getAnything": True, "listItems": False}
    assert len(revision["warnings"]) == 1
    assert "listItems" in revision["warnings"][0]
