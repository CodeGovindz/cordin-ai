"""Workspaces, roles and invites through the API, as signed-in browsers (Task 5d)."""

from fastapi import FastAPI

from cordin.api.security import WORKSPACE_HEADER
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in


def invite_and_join(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, role: str, workspace: str | None = None
) -> SignedIn:
    """A new user, invited by `owner` into `workspace` with `role`, who accepts."""
    member = sign_in(app, cognito)
    me = member.client.get("/v1/me").json()
    ws = workspace or owner.tenant_id
    created = owner.client.post(
        f"/v1/workspaces/{ws}/invites", json={"email": me["user"]["email"], "role": role}
    )
    assert created.status_code == 201, created.text
    invites = member.client.get("/v1/me/invites").json()["items"]
    assert [i["workspace_id"] for i in invites] == [ws]
    accepted = member.client.post(f"/v1/me/invites/{invites[0]['id']}/accept")
    assert accepted.status_code == 200, accepted.text
    member.client.headers[WORKSPACE_HEADER] = ws
    return member


# ----------------------------------------------------------------- default workspace


def test_first_sign_in_creates_a_workspace_with_me_as_owner(user: SignedIn) -> None:
    listed = user.client.get("/v1/workspaces").json()["items"]

    assert listed == [{"id": user.tenant_id, "name": "My workspace", "role": "owner"}]
    detail = user.client.get(f"/v1/workspaces/{user.tenant_id}").json()
    assert (detail["role"], detail["member_count"]) == ("owner", 1)


def test_signing_in_again_keeps_the_same_workspace(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    again = sign_in(auth_app, cognito, sub=user.sub)

    assert again.tenant_id == user.tenant_id
    assert len(again.client.get("/v1/workspaces").json()["items"]) == 1


def test_create_another_workspace_and_switch_with_the_header(user: SignedIn) -> None:
    created = user.client.post("/v1/workspaces", json={"name": "  Side project  "})
    assert created.status_code == 201
    other = created.json()["id"]
    assert created.json()["name"] == "Side project"

    agent = user.client.post(
        "/v1/agents", json=spec_payload(name="in side"), headers={WORKSPACE_HEADER: other}
    ).json()

    default_list = user.client.get("/v1/agents").json()["items"]
    other_list = user.client.get("/v1/agents", headers={WORKSPACE_HEADER: other}).json()["items"]
    assert [a["id"] for a in other_list] == [agent["id"]]
    assert agent["id"] not in [a["id"] for a in default_list]


def test_workspace_name_is_validated(user: SignedIn) -> None:
    for name in ["", " ", "x" * 81, "bad\nname"]:
        assert user.client.post("/v1/workspaces", json={"name": name}).status_code == 422


# ----------------------------------------------------------------- roles


def test_viewer_reads_but_cannot_change_or_test(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    agent = user.client.post("/v1/agents", json=spec_payload()).json()
    viewer = invite_and_join(user, auth_app, cognito, "viewer").client

    assert viewer.get("/v1/agents").status_code == 200
    assert viewer.get(f"/v1/agents/{agent['id']}").status_code == 200
    for resp in (
        viewer.post("/v1/agents", json=spec_payload()),
        viewer.put(f"/v1/agents/{agent['id']}", json=spec_payload(), headers={"If-Match": '"1"'}),
        viewer.delete(f"/v1/agents/{agent['id']}"),
        viewer.post(f"/v1/agents/{agent['id']}/test-chat", json={"message": "hi"}),
        viewer.post(
            f"/v1/workspaces/{user.tenant_id}/invites", json={"email": "a@b.co", "role": "viewer"}
        ),
    ):
        assert (resp.status_code, resp.json()["error"]["code"]) == (403, "forbidden")


def test_builder_edits_agents_but_cannot_manage_members(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    builder = invite_and_join(user, auth_app, cognito, "builder")

    assert builder.client.post("/v1/agents", json=spec_payload()).status_code == 201
    assert builder.client.get(f"/v1/workspaces/{user.tenant_id}/members").status_code == 200
    forbidden = [
        builder.client.post(
            f"/v1/workspaces/{user.tenant_id}/invites", json={"email": "a@b.co", "role": "viewer"}
        ),
        builder.client.get(f"/v1/workspaces/{user.tenant_id}/invites"),
        builder.client.patch(
            f"/v1/workspaces/{user.tenant_id}/members/{user.sub}", json={"role": "viewer"}
        ),
        builder.client.delete(f"/v1/workspaces/{user.tenant_id}/members/{user.sub}"),
    ]
    assert [r.status_code for r in forbidden] == [403, 403, 403, 403]


def test_role_change_applies_to_the_next_request(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    builder = invite_and_join(user, auth_app, cognito, "builder")
    assert builder.client.post("/v1/agents", json=spec_payload()).status_code == 201

    changed = user.client.patch(
        f"/v1/workspaces/{user.tenant_id}/members/{builder.sub}", json={"role": "viewer"}
    )

    assert changed.json()["role"] == "viewer"
    assert builder.client.post("/v1/agents", json=spec_payload()).status_code == 403


def test_removed_member_loses_access_at_once(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    builder = invite_and_join(user, auth_app, cognito, "builder")

    assert (
        user.client.delete(f"/v1/workspaces/{user.tenant_id}/members/{builder.sub}").status_code
        == 204
    )

    resp = builder.client.get("/v1/agents")  # still sends the old workspace header
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "not_found")
    assert user.tenant_id not in [
        w["id"] for w in builder.client.get("/v1/workspaces").json()["items"]
    ]


def test_member_can_leave_and_last_owner_cannot(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    viewer = invite_and_join(user, auth_app, cognito, "viewer")

    assert (
        viewer.client.delete(f"/v1/workspaces/{user.tenant_id}/members/{viewer.sub}").status_code
        == 204
    )
    last = user.client.delete(f"/v1/workspaces/{user.tenant_id}/members/{user.sub}")
    assert (last.status_code, last.json()["error"]["code"]) == (409, "last_owner")


# ----------------------------------------------------------------- invites


def test_invite_is_only_visible_to_the_invited_address(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    user.client.post(
        f"/v1/workspaces/{user.tenant_id}/invites",
        json={"email": "invited@example.com", "role": "viewer"},
    )
    stranger = sign_in(auth_app, cognito, email="stranger@example.com").client
    invite_id = user.client.get(f"/v1/workspaces/{user.tenant_id}/invites").json()["items"][0]["id"]

    assert stranger.get("/v1/me/invites").json()["items"] == []
    resp = stranger.post(f"/v1/me/invites/{invite_id}/accept")
    assert resp.status_code == 404
    invited = sign_in(auth_app, cognito, email="Invited@Example.com").client
    assert [i["id"] for i in invited.get("/v1/me/invites").json()["items"]] == [invite_id]


def test_google_only_account_cannot_accept_by_unverified_email(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    """The Google address is custom:google_email, which Cognito does not verify for us."""
    from tests.db.test_google_linking import GMAIL, google_sign_in

    user.client.post(
        f"/v1/workspaces/{user.tenant_id}/invites", json={"email": GMAIL, "role": "viewer"}
    )
    invite_id = user.client.get(f"/v1/workspaces/{user.tenant_id}/invites").json()["items"][0]["id"]
    google_only = google_sign_in(auth_app, cognito)

    assert google_only.get("/v1/me/invites").json()["items"] == []
    resp = google_only.post(f"/v1/me/invites/{invite_id}/accept")
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "email_not_verified")


def test_invite_validation(user: SignedIn) -> None:
    path = f"/v1/workspaces/{user.tenant_id}/invites"
    for body in [
        {"email": "not-an-email", "role": "viewer"},
        {"email": "a@b.co", "role": "admin"},
        {"email": "a@b.co", "role": "viewer", "extra": 1},
    ]:
        assert user.client.post(path, json=body).status_code == 422


def test_revoked_invite_cannot_be_accepted(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    path = f"/v1/workspaces/{user.tenant_id}/invites"
    invite = user.client.post(path, json={"email": "rev@example.com", "role": "viewer"}).json()
    assert user.client.delete(f"{path}/{invite['id']}").status_code == 204
    invited = sign_in(auth_app, cognito, email="rev@example.com").client

    assert invited.post(f"/v1/me/invites/{invite['id']}/accept").status_code == 404
