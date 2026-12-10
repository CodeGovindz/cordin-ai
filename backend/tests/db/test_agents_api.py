"""The /v1/agents API end to end, backed by DynamoDB Local, as a signed-in browser."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in


def test_create_get_update_delete_flow(user: SignedIn) -> None:
    api = user.client
    created = api.post("/v1/agents", json=spec_payload())
    assert created.status_code == 201
    agent = created.json()
    assert created.headers["etag"] == '"1"'
    assert created.headers["location"] == f"/v1/agents/{agent['id']}"
    assert "tenant_id" not in agent

    fetched = api.get(f"/v1/agents/{agent['id']}")
    assert fetched.json() == agent

    updated = api.put(
        f"/v1/agents/{agent['id']}",
        json=spec_payload(name="Renamed"),
        headers={"If-Match": fetched.headers["etag"]},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Renamed"
    assert updated.headers["etag"] == '"2"'

    assert api.delete(f"/v1/agents/{agent['id']}").status_code == 204
    assert api.get(f"/v1/agents/{agent['id']}").status_code == 404


def test_update_requires_if_match(user: SignedIn) -> None:
    agent = user.client.post("/v1/agents", json=spec_payload()).json()

    response = user.client.put(f"/v1/agents/{agent['id']}", json=spec_payload())

    assert response.status_code == 428
    assert response.json()["error"]["code"] == "precondition_required"


def test_stale_etag_returns_412(user: SignedIn) -> None:
    api = user.client
    agent = api.post("/v1/agents", json=spec_payload()).json()
    path = f"/v1/agents/{agent['id']}"
    api.put(path, json=spec_payload(name="A"), headers={"If-Match": '"1"'})

    stale = api.put(path, json=spec_payload(name="B"), headers={"If-Match": '"1"'})

    assert stale.status_code == 412
    assert stale.json()["error"]["code"] == "precondition_failed"
    assert api.get(path).json()["name"] == "A"


def test_malformed_etag_returns_400(user: SignedIn) -> None:
    agent = user.client.post("/v1/agents", json=spec_payload()).json()

    response = user.client.put(
        f"/v1/agents/{agent['id']}", json=spec_payload(), headers={"If-Match": "W/1"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_etag"


def test_unknown_fields_are_rejected(user: SignedIn) -> None:
    response = user.client.post(
        "/v1/agents", json=spec_payload(skills=[{"git": {"url": "https://x"}}])
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_list_with_pagination(user: SignedIn) -> None:
    api = user.client
    ids = {api.post("/v1/agents", json=spec_payload(name=f"a{i}")).json()["id"] for i in range(3)}

    first = api.get("/v1/agents?limit=2").json()
    second = api.get(f"/v1/agents?limit=2&cursor={first['next_cursor']}").json()

    assert {a["id"] for a in first["items"] + second["items"]} == ids


def test_bad_cursor_returns_400(user: SignedIn) -> None:
    response = user.client.get("/v1/agents?cursor=garbage!!")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_cursor"


def test_other_user_gets_404_everywhere(
    user: SignedIn, auth_app: FastAPI, cognito: FakeCognito
) -> None:
    agent = user.client.post("/v1/agents", json=spec_payload()).json()
    path = f"/v1/agents/{agent['id']}"
    other = sign_in(auth_app, cognito).client

    assert other.get(path).status_code == 404
    assert other.put(path, json=spec_payload(), headers={"If-Match": '"1"'}).status_code == 404
    assert other.delete(path).status_code == 404
    assert other.get("/v1/agents").json()["items"] == []
    assert user.client.get(path).json()["revision"] == 1


def test_signed_out_browser_gets_401(api: TestClient) -> None:
    response = api.get("/v1/agents")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_old_dev_tenant_header_does_nothing(api: TestClient) -> None:
    response = api.get("/v1/agents", headers={"X-Dev-Tenant-Id": "acme"})

    assert response.status_code == 401


def test_path_rejects_malformed_agent_id(user: SignedIn) -> None:
    assert user.client.get("/v1/agents/not-an-id").status_code == 422
