"""Request size limit and security headers (Task 10d)."""

import asyncio
from collections.abc import Iterator
from typing import cast

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from cordin.core.http_guard import (
    MAX_BODY_BYTES,
    MAX_DISCARD_BYTES,
    SECURITY_HEADERS,
    HttpGuardMiddleware,
)

reached: list[int] = []


@pytest.fixture
def guarded(app: FastAPI) -> Iterator[TestClient]:
    @app.post("/_test/echo")
    async def echo(request: Request) -> dict[str, int]:
        body = await request.body()
        reached.append(len(body))
        return {"bytes": len(body)}

    @app.get("/_test/crash")
    def crash() -> None:
        raise RuntimeError("boom")

    reached.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_a_body_at_the_limit_reaches_the_route(guarded: TestClient) -> None:
    resp = guarded.post("/_test/echo", content=b"x" * MAX_BODY_BYTES)
    assert resp.status_code == 200
    assert resp.json() == {"bytes": MAX_BODY_BYTES}


def test_a_larger_body_is_refused_before_the_app_sees_it(guarded: TestClient) -> None:
    resp = guarded.post("/_test/echo", content=b"x" * (MAX_BODY_BYTES + 1))
    assert resp.status_code == 413
    error = resp.json()["error"]
    assert error["code"] == "request_too_large"
    assert error["request_id"] == resp.headers["x-request-id"]
    assert reached == []


def test_a_streamed_body_is_counted_too(guarded: TestClient) -> None:
    """A chunked upload has no Content-Length; the middleware counts what arrives."""

    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            yield b"x" * (MAX_BODY_BYTES // 4)

    resp = guarded.post("/_test/echo", content=chunks())
    assert resp.status_code == 413
    assert reached == []


def test_an_unauthenticated_route_is_also_limited(guarded: TestClient) -> None:
    resp = guarded.post("/v1/agents", content=b"{" + b" " * MAX_BODY_BYTES + b"}")
    assert resp.status_code == 413


def refused_upload(pieces: int, *, declared: bool) -> tuple[int, dict[bytes, bytes], int]:
    """Drive the middleware with `pieces` MiB of body. Returns how many pieces had been
    read when the answer started, the answer's headers and its status."""
    read = 0
    seen: dict[str, object] = {}

    async def receive() -> Message:
        nonlocal read
        read += 1
        return {"type": "http.request", "body": b"x" * 2**20, "more_body": read < pieces}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            seen.update(read=read, headers=dict(message["headers"]), status=message["status"])

    async def never(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the app must not see a refused body")

    length = [(b"content-length", str(pieces * 2**20).encode())] if declared else []
    scope: Scope = {"type": "http", "method": "POST", "path": "/v1/agents", "headers": length}
    asyncio.run(HttpGuardMiddleware(never)(scope, receive, send))
    assert seen["status"] == 413
    return cast(int, seen["read"]), cast("dict[bytes, bytes]", seen["headers"]), read


@pytest.mark.parametrize("declared", [True, False])
def test_a_refused_body_is_read_to_the_end_before_the_answer(declared: bool) -> None:
    """Answering while the sender still writes turned 413 into 502 on Lambda."""
    read_at_answer, headers, _ = refused_upload(5, declared=declared)
    assert read_at_answer == 5
    assert b"connection" not in headers


@pytest.mark.parametrize("declared", [True, False])
def test_an_endless_body_is_not_read_to_the_end(declared: bool) -> None:
    pieces = 4 * MAX_DISCARD_BYTES // 2**20
    read_at_answer, headers, _ = refused_upload(pieces, declared=declared)
    assert read_at_answer == MAX_DISCARD_BYTES // 2**20 + 1
    assert headers[b"connection"] == b"close"


@pytest.mark.parametrize("path", ["/health", "/_test/crash", "/v1/agents", "/no-such-route"])
def test_every_response_carries_the_security_headers(guarded: TestClient, path: str) -> None:
    resp = guarded.get(path)
    for name, value in SECURITY_HEADERS.items():
        assert resp.headers.get(name) == value, (path, name)


def test_a_route_can_set_its_own_cache_policy() -> None:
    app = FastAPI()

    @app.get("/stream")
    def stream() -> object:
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("x", headers={"Cache-Control": "no-cache"})

    app.add_middleware(HttpGuardMiddleware)
    resp = TestClient(app).get("/stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-content-type-options"] == "nosniff"
