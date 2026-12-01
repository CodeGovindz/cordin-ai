"""Every failure path must return the same error shape, including the request ID."""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from cordin.core.errors import ConflictError, NotFoundError


class _Payload(BaseModel):
    count: int


@pytest.fixture
def app_with_failing_routes(app: FastAPI) -> FastAPI:
    @app.get("/_test/not-found")
    def raise_not_found() -> None:
        raise NotFoundError("Agent not found.")

    @app.get("/_test/conflict")
    def raise_conflict() -> None:
        raise ConflictError("Agent was modified by another request.")

    @app.post("/_test/validate")
    def validate(payload: _Payload) -> _Payload:
        return payload

    @app.get("/_test/crash")
    def crash() -> None:
        raise RuntimeError("secret internal detail")

    return app


@pytest.fixture
def failing_client(app_with_failing_routes: FastAPI) -> TestClient:
    # Return 500 responses instead of re-raising, as a real server would.
    return TestClient(app_with_failing_routes, raise_server_exceptions=False)


def _assert_error_shape(body: dict[str, Any], *, code: str, request_id: str) -> None:
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "request_id", "details"}
    assert error["code"] == code
    assert isinstance(error["message"], str)
    assert error["message"]
    assert error["request_id"] == request_id


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/_test/not-found", 404, "not_found"),
        ("GET", "/_test/conflict", 409, "conflict"),
        ("GET", "/no-such-route", 404, "not_found"),
        ("DELETE", "/health", 405, "method_not_allowed"),
        ("GET", "/_test/crash", 500, "internal_error"),
    ],
)
def test_errors_share_one_shape(
    failing_client: TestClient, method: str, path: str, status: int, code: str
) -> None:
    response = failing_client.request(method, path)

    assert response.status_code == status
    _assert_error_shape(response.json(), code=code, request_id=response.headers["x-request-id"])


def test_validation_error_lists_each_invalid_field(failing_client: TestClient) -> None:
    response = failing_client.post("/_test/validate", json={"count": "not-a-number"})

    assert response.status_code == 422
    body = response.json()
    _assert_error_shape(body, code="validation_error", request_id=response.headers["x-request-id"])
    assert body["error"]["details"] == [
        {
            "field": "body.count",
            "issue": "Input should be a valid integer, unable to parse string as an integer",
        }
    ]


def test_unexpected_error_does_not_leak_internals(failing_client: TestClient) -> None:
    response = failing_client.get("/_test/crash")

    assert "secret internal detail" not in response.text
    assert response.json()["error"]["message"] == "An unexpected error occurred."


def test_safe_client_request_id_is_echoed(failing_client: TestClient) -> None:
    response = failing_client.get("/_test/not-found", headers={"x-request-id": "client-abc-12345"})

    assert response.headers["x-request-id"] == "client-abc-12345"
    assert response.json()["error"]["request_id"] == "client-abc-12345"


@pytest.mark.parametrize(
    "unsafe",
    [b"short", b"has space in it", b"x" * 129, b"ctrl\x01chars-1234", b"caf\xe9-latin1-id"],
)
def test_unsafe_client_request_id_is_replaced(failing_client: TestClient, unsafe: bytes) -> None:
    response = failing_client.get("/health", headers={b"x-request-id": unsafe})

    assert response.headers.get_list("x-request-id") != [unsafe.decode("latin-1")]
    assert len(response.headers["x-request-id"]) == 32


@pytest.mark.parametrize("path", ["/health", "/_test/not-found", "/_test/crash"])
def test_response_has_exactly_one_request_id_header(failing_client: TestClient, path: str) -> None:
    response = failing_client.get(path)

    assert len(response.headers.get_list("x-request-id")) == 1
