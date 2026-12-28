"""Versions, publishing, approval, rollback, deletion and the audit log over the API
(Task 7a, ADR-0005)."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.domain.lifecycle import AgentVersion, Deployment, Manifest
from tests.conftest import make_auth_app
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


@pytest.fixture
def owner(auth_app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(auth_app, cognito)


Join = Callable[[str], SignedIn]


@pytest.fixture
def join(owner: SignedIn, auth_app: FastAPI, cognito: FakeCognito) -> Join:
    def add(role: str) -> SignedIn:
        return invite_and_join(owner, auth_app, cognito, role)

    return add


def new_agent(who: SignedIn, **spec: Any) -> str:
    resp = who.client.post("/v1/agents", json=spec_payload(**spec))
    assert resp.status_code == 201, resp.text
    agent_id: str = resp.json()["id"]
    return agent_id


def snapshot(who: SignedIn, agent_id: str, revision: int = 1) -> dict[str, Any]:
    resp = who.client.post(f"/v1/agents/{agent_id}/versions", headers={"If-Match": f'"{revision}"'})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def publish(who: SignedIn, agent_id: str, version: int) -> dict[str, Any]:
    resp = who.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": version})
    assert resp.status_code == 202, resp.text
    body: dict[str, Any] = resp.json()
    return body


def pointer(who: SignedIn, agent_id: str) -> tuple[str | None, str | None, str | None]:
    body = who.client.get(f"/v1/agents/{agent_id}/deployments").json()
    return body["live"], body["previous"], body["candidate"]


def audit(who: SignedIn) -> list[dict[str, Any]]:
    resp = who.client.get(f"/v1/workspaces/{who.tenant_id}/audit")
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


def require_approval(who: SignedIn, value: bool) -> Any:
    return who.client.put(
        f"/v1/workspaces/{who.tenant_id}/settings", json={"require_approval": value}
    )


# ----------------------------------------------------------------- versions


def test_version_is_an_immutable_snapshot_of_the_draft(owner: SignedIn) -> None:
    agent_id = new_agent(owner, instructions="First instructions.")
    v1 = snapshot(owner, agent_id)
    owner.client.put(
        f"/v1/agents/{agent_id}",
        json=spec_payload(instructions="Second instructions."),
        headers={"If-Match": '"1"'},
    )
    v2 = snapshot(owner, agent_id, revision=2)

    assert (v1["number"], v1["draft_revision"]) == (1, 1)
    assert (v2["number"], v2["draft_revision"]) == (2, 2)
    stored = owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()
    assert stored["spec"]["instructions"] == "First instructions."
    assert stored["spec_hash"] == v1["spec_hash"] != v2["spec_hash"]
    listed = owner.client.get(f"/v1/agents/{agent_id}/versions").json()
    assert [v["number"] for v in listed["items"]] == [2, 1]


def test_version_needs_the_current_etag(owner: SignedIn) -> None:
    agent_id = new_agent(owner)

    missing = owner.client.post(f"/v1/agents/{agent_id}/versions")
    stale = owner.client.post(f"/v1/agents/{agent_id}/versions", headers={"If-Match": '"7"'})

    assert missing.status_code == 428
    assert stale.status_code == 412
    assert owner.client.get(f"/v1/agents/{agent_id}/versions").json()["items"] == []


def test_versions_page_newest_first(owner: SignedIn) -> None:
    agent_id = new_agent(owner)
    for _ in range(3):
        snapshot(owner, agent_id)

    first = owner.client.get(f"/v1/agents/{agent_id}/versions?limit=2").json()
    second = owner.client.get(
        f"/v1/agents/{agent_id}/versions?limit=2&before={first['next_before']}"
    ).json()

    assert [v["number"] for v in first["items"]] == [3, 2]
    assert [v["number"] for v in second["items"]] == [1]
    assert second["next_before"] is None


def test_roles_for_versions_and_publishing(owner: SignedIn, join: Join) -> None:
    agent_id = new_agent(owner)
    viewer, builder = join("viewer"), join("builder")

    assert (
        viewer.client.post(
            f"/v1/agents/{agent_id}/versions", headers={"If-Match": '"1"'}
        ).status_code
        == 403
    )
    snapshot(builder, agent_id)
    denied = viewer.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert denied.status_code == 403
    assert viewer.client.get(f"/v1/agents/{agent_id}/versions/1").status_code == 200
    assert publish(builder, agent_id, 1)["state"] == "live"


# ----------------------------------------------------------------- publishing


def test_publish_without_approval_goes_live_as_self_approved(owner: SignedIn) -> None:
    agent_id = new_agent(owner)
    version = snapshot(owner, agent_id)

    deployment = publish(owner, agent_id, 1)

    assert deployment["state"] == "live"
    assert (deployment["approver"], deployment["self_approved"]) == (owner.sub, True)
    manifest = deployment["manifest"]
    assert manifest["builder"] == "local"
    assert (manifest["version"], manifest["spec_hash"]) == (1, version["spec_hash"])
    assert manifest["model_id"] == "us.amazon.nova-2-lite-v1:0"
    assert manifest["harness_id"] is None  # filled by the AgentCore builder (Task 9)
    assert pointer(owner, agent_id) == (deployment["id"], None, None)


def test_publishing_moves_live_to_previous_then_retires_it(owner: SignedIn) -> None:
    agent_id = new_agent(owner)
    for _ in range(3):
        snapshot(owner, agent_id)

    first = publish(owner, agent_id, 1)["id"]
    second = publish(owner, agent_id, 2)["id"]
    third = publish(owner, agent_id, 3)["id"]

    assert pointer(owner, agent_id) == (third, second, None)
    states = {
        d["id"]: d["state"]
        for d in owner.client.get(f"/v1/agents/{agent_id}/deployments").json()["items"]
    }
    assert states == {first: "retired", second: "previous", third: "live"}


def test_unknown_version_and_agent(owner: SignedIn) -> None:
    agent_id = new_agent(owner)

    unknown_version = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 5})
    unknown_agent = owner.client.post(f"/v1/agents/agt_{'0' * 32}/deployments", json={"version": 1})

    assert unknown_version.status_code == 404
    assert unknown_agent.status_code == 404


# ----------------------------------------------------------------- rollback


def test_rollback_swaps_live_and_previous(owner: SignedIn, join: Join) -> None:
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    snapshot(owner, agent_id)
    first = publish(owner, agent_id, 1)["id"]
    second = publish(owner, agent_id, 2)["id"]
    builder = join("builder")

    flipped = builder.client.post(f"/v1/agents/{agent_id}/rollback")

    assert flipped.status_code == 200
    assert flipped.json() == {"live": first, "previous": second, "candidate": None}
    assert owner.client.get(f"/v1/agents/{agent_id}/deployments/{first}").json()["state"] == "live"
    # Rolling back again returns to where we were.
    owner.client.post(f"/v1/agents/{agent_id}/rollback")
    assert pointer(owner, agent_id) == (second, first, None)


def test_rollback_needs_a_previous_deployment(owner: SignedIn, join: Join) -> None:
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)

    resp = owner.client.post(f"/v1/agents/{agent_id}/rollback")

    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "no_previous_deployment")
    assert join("viewer").client.post(f"/v1/agents/{agent_id}/rollback").status_code == 403


# ----------------------------------------------------------------- approval


def test_approval_needs_two_owners(owner: SignedIn, join: Join) -> None:
    alone = require_approval(owner, True)
    assert (alone.status_code, alone.json()["error"]["code"]) == (
        409,
        "approval_needs_two_owners",
    )

    second = join("owner")
    assert require_approval(owner, True).json() == {"require_approval": True}

    demote = owner.client.patch(
        f"/v1/workspaces/{owner.tenant_id}/members/{second.sub}", json={"role": "builder"}
    )
    leave = second.client.delete(f"/v1/workspaces/{owner.tenant_id}/members/{second.sub}")
    assert (demote.status_code, demote.json()["error"]["code"]) == (
        409,
        "approval_needs_two_owners",
    )
    assert leave.status_code == 409

    require_approval(owner, False)
    demoted = owner.client.patch(
        f"/v1/workspaces/{owner.tenant_id}/members/{second.sub}", json={"role": "builder"}
    )
    assert demoted.status_code == 200
    assert (
        join("builder")
        .client.put(f"/v1/workspaces/{owner.tenant_id}/settings", json={"require_approval": False})
        .status_code
        == 403
    )


def test_another_owner_must_approve(owner: SignedIn, join: Join) -> None:
    second_owner, builder = join("owner"), join("builder")
    require_approval(owner, True)
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)

    waiting = publish(owner, agent_id, 1)
    assert waiting["state"] == "awaiting_approval"
    assert pointer(owner, agent_id) == (None, None, waiting["id"])
    approve_url = f"/v1/agents/{agent_id}/deployments/{waiting['id']}/approve"

    self_approval = owner.client.post(approve_url)
    assert (self_approval.status_code, self_approval.json()["error"]["code"]) == (
        403,
        "self_approval_not_allowed",
    )
    assert builder.client.post(approve_url).status_code == 403

    approved = second_owner.client.post(approve_url)
    assert approved.status_code == 200
    body = approved.json()
    assert (body["state"], body["approver"], body["self_approved"]) == (
        "live",
        second_owner.sub,
        False,
    )
    assert pointer(owner, agent_id) == (waiting["id"], None, None)
    again = second_owner.client.post(approve_url)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "not_awaiting_approval")


def test_builder_publishes_and_any_owner_approves(owner: SignedIn, join: Join) -> None:
    join("owner")
    builder = join("builder")
    require_approval(owner, True)
    agent_id = new_agent(builder)
    snapshot(builder, agent_id)

    waiting = publish(builder, agent_id, 1)
    approved = owner.client.post(f"/v1/agents/{agent_id}/deployments/{waiting['id']}/approve")

    assert approved.json()["state"] == "live"


def test_reject_frees_the_candidate_and_one_deployment_at_a_time(
    owner: SignedIn, join: Join
) -> None:
    second_owner = join("owner")
    require_approval(owner, True)
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    waiting = publish(owner, agent_id, 1)

    busy = owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "deployment_in_progress")

    rejected = second_owner.client.post(
        f"/v1/agents/{agent_id}/deployments/{waiting['id']}/reject",
        json={"reason": "Instructions are too vague."},
    )
    assert rejected.json()["state"] == "rejected"
    assert rejected.json()["reason"] == "Instructions are too vague."
    assert pointer(owner, agent_id) == (None, None, None)
    assert publish(owner, agent_id, 1)["state"] == "awaiting_approval"


def test_turning_approval_off_lets_the_publisher_approve(owner: SignedIn, join: Join) -> None:
    join("owner")
    require_approval(owner, True)
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    waiting = publish(owner, agent_id, 1)

    require_approval(owner, False)
    approved = owner.client.post(f"/v1/agents/{agent_id}/deployments/{waiting['id']}/approve")

    assert (approved.json()["state"], approved.json()["self_approved"]) == ("live", True)


# ----------------------------------------------------------------- deletion


def test_only_owners_delete_a_published_agent(owner: SignedIn, join: Join) -> None:
    builder = join("builder")
    draft_only = new_agent(builder)
    published = new_agent(builder)
    snapshot(builder, published)
    publish(builder, published, 1)

    assert builder.client.delete(f"/v1/agents/{draft_only}").status_code == 204
    denied = builder.client.delete(f"/v1/agents/{published}")
    assert denied.status_code == 403

    assert owner.client.delete(f"/v1/agents/{published}").status_code == 204
    assert owner.client.get(f"/v1/agents/{published}").status_code == 404
    assert owner.client.get(f"/v1/agents/{published}/versions").status_code == 404
    assert owner.client.get(f"/v1/agents/{published}/versions/1").status_code == 404


def test_agent_with_a_deployment_waiting_cannot_be_deleted(owner: SignedIn, join: Join) -> None:
    join("owner")
    require_approval(owner, True)
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)

    resp = owner.client.delete(f"/v1/agents/{agent_id}")

    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "deployment_in_progress")


# ----------------------------------------------------------------- audit


def test_changes_are_audited_newest_first(owner: SignedIn, join: Join) -> None:
    second = join("owner")
    require_approval(owner, True)
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    waiting = publish(owner, agent_id, 1)
    second.client.post(f"/v1/agents/{agent_id}/deployments/{waiting['id']}/approve")
    owner.client.put(f"/v1/workspaces/{owner.tenant_id}/budget", json={"monthly_micro_usd": 5})

    entries = audit(owner)

    assert [e["action"] for e in entries[:5]] == [
        "workspace.budget_changed",
        "deployment.approved",
        "deployment.started",
        "version.created",
        "workspace.settings_changed",
    ]
    approved = entries[1]
    assert (approved["actor"], approved["target"]) == (second.sub, waiting["id"])
    assert approved["details"]["self_approved"] is False
    # Joining through an invite is audited too (invite created, then accepted).
    assert {"invite.created", "invite.accepted"} <= {e["action"] for e in entries}


def test_audit_is_owner_only_and_pages(owner: SignedIn, join: Join) -> None:
    builder = join("builder")
    for value in (5, 6, 7):
        owner.client.put(
            f"/v1/workspaces/{owner.tenant_id}/budget", json={"monthly_micro_usd": value}
        )

    assert builder.client.get(f"/v1/workspaces/{owner.tenant_id}/audit").status_code == 403
    first = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/audit?limit=2").json()
    second = owner.client.get(
        f"/v1/workspaces/{owner.tenant_id}/audit?limit=2&cursor={first['next_cursor']}"
    ).json()
    assert [e["details"]["monthly_micro_usd"] for e in first["items"]] == [7, 6]
    assert second["items"][0]["details"]["monthly_micro_usd"] == 5
    bad = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/audit?cursor=bm9wZQ")
    assert bad.status_code == 400


# ----------------------------------------------------------------- build failure


class BrokenBuilder:
    name = "broken"

    def record_for(self, agent_id: str) -> None:
        return None

    def build(self, deployment: Deployment, version: AgentVersion) -> Manifest:
        raise RuntimeError("no capacity")


@pytest.fixture
def broken_app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
) -> FastAPI:
    return make_auth_app(
        settings, bedrock_stub[0], dynamodb_local, cognito, builder=BrokenBuilder()
    )


def test_failed_build_frees_the_candidate(broken_app: FastAPI, cognito: FakeCognito) -> None:
    who = sign_in(broken_app, cognito)
    agent_id = new_agent(who)
    snapshot(who, agent_id)

    failed = publish(who, agent_id, 1)

    assert failed["state"] == "build_failed"
    assert "no capacity" not in str(failed)
    assert pointer(who, agent_id) == (None, None, None)
    assert audit(who)[0]["action"] == "deployment.build_failed"
    assert publish(who, agent_id, 1)["state"] == "build_failed"  # can be retried
