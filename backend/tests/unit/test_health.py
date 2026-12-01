from fastapi.testclient import TestClient

from cordin import __version__


def test_health_returns_ok_with_service_and_version(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "cordin-api", "version": __version__}


def test_health_response_carries_request_id(client: TestClient) -> None:
    response = client.get("/health")

    assert len(response.headers["x-request-id"]) == 32  # uuid4 hex
