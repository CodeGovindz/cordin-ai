"""The /v1/agents API end to end, backed by DynamoDB Local."""

import uuid

from fastapi.testclient import TestClient

from tests.support.agents import spec_payload


def headers(tenant: str, **extra: str) -> dict[str, str]:
    return {"X-Dev-Tenant-Id": tenant, **extra}


def test_create_get_update_delete_flow(api: TestClient, tenant_id: str) -> None:
    created = api.post("/v1/agents", json=spec_payload(), headers=headers(tenant_id))
    assert created.status_code == 201
    agent = created.json()
    assert created.headers["etag"] == '"1"'
    assert created.headers["location"] == f"/v1/agents/{agent['id']}"
    assert "tenant_id" not in agent

    fetched = api.get(f"/v1/agents/{agent['id']}", headers=headers(tenant_id))
    assert fetched.json() == agent

    updated = api.put(
        f"/v1/agents/{agent['id']}",
        json=spec_payload(name="Renamed"),
        headers=headers(tenant_id, **{"If-Match": fetched.headers["etag"]}),
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Renamed"
    assert updated.headers["etag"] == '"2"'

    assert api.delete(f"/v1/agents/{agent['id']}", headers=headers(tenant_id)).status_code == 204
    assert api.get(f"/v1/agents/{agent['id']}", headers=headers(tenant_id)).status_code == 404


def test_update_requires_if_match(api: TestClient, tenant_id: str) -> None:
    agent = api.post("/v1/agents", json=spec_payload(), headers=headers(tenant_id)).json()

    response = api.put(f"/v1/agents/{agent['id']}", json=spec_payload(), headers=headers(tenant_id))

    assert response.status_code == 428
    assert response.json()["error"]["code"] == "precondition_required"


def test_stale_etag_returns_412(api: TestClient, tenant_id: str) -> None:
    agent = api.post("/v1/agents", json=spec_payload(), headers=headers(tenant_id)).json()
    path = f"/v1/agents/{agent['id']}"
    api.put(path, json=spec_payload(name="A"), headers=headers(tenant_id, **{"If-Match": '"1"'}))

    stale = api.put(
        path, json=spec_payload(name="B"), headers=headers(tenant_id, **{"If-Match": '"1"'})
    )

    assert stale.status_code == 412
    assert stale.json()["error"]["code"] == "precondition_failed"
    assert api.get(path, headers=headers(tenant_id)).json()["name"] == "A"


def test_malformed_etag_returns_400(api: TestClient, tenant_id: str) -> None:
    agent = api.post("/v1/agents", json=spec_payload(), headers=headers(tenant_id)).json()

    response = api.put(
        f"/v1/agents/{agent['id']}",
        json=spec_payload(),
        headers=headers(tenant_id, **{"If-Match": "W/1"}),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_etag"


def test_unknown_fields_are_rejected(api: TestClient, tenant_id: str) -> None:
    response = api.post(
        "/v1/agents",
        json=spec_payload(skills=[{"git": {"url": "https://x"}}]),
        headers=headers(tenant_id),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_list_with_pagination(api: TestClient, tenant_id: str) -> None:
    ids = {
        api.post("/v1/agents", json=spec_payload(name=f"a{i}"), headers=headers(tenant_id)).json()[
            "id"
        ]
        for i in range(3)
    }

    first = api.get("/v1/agents?limit=2", headers=headers(tenant_id)).json()
    second = api.get(
        f"/v1/agents?limit=2&cursor={first['next_cursor']}", headers=headers(tenant_id)
    ).json()

    assert {a["id"] for a in first["items"] + second["items"]} == ids


def test_bad_cursor_returns_400(api: TestClient, tenant_id: str) -> None:
    response = api.get("/v1/agents?cursor=garbage!!", headers=headers(tenant_id))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_cursor"


def test_other_tenant_gets_404_everywhere(api: TestClient, tenant_id: str) -> None:
    agent = api.post("/v1/agents", json=spec_payload(), headers=headers(tenant_id)).json()
    path = f"/v1/agents/{agent['id']}"
    other = headers(f"t-{uuid.uuid4().hex[:16]}")

    assert api.get(path, headers=other).status_code == 404
    assert (
        api.put(path, json=spec_payload(), headers={**other, "If-Match": '"1"'}).status_code == 404
    )
    assert api.delete(path, headers=other).status_code == 404
    assert api.get("/v1/agents", headers=other).json()["items"] == []
    assert api.get(path, headers=headers(tenant_id)).json()["revision"] == 1


def test_missing_or_invalid_tenant_header(api: TestClient) -> None:
    missing = api.get("/v1/agents")
    invalid = api.get("/v1/agents", headers={"X-Dev-Tenant-Id": "UPPER/../x"})

    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthenticated"
    assert invalid.status_code == 422


def test_path_rejects_malformed_agent_id(api: TestClient, tenant_id: str) -> None:
    assert api.get("/v1/agents/not-an-id", headers=headers(tenant_id)).status_code == 422
