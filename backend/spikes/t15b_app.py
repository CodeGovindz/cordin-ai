"""The temporary app of the Task 15b hosting spike (`t15b_hosting.py`).

FastAPI behind Cordin's own middleware, with routes that show what API Gateway and Lambda
do to streams, disconnects, uploads, cookies and headers. It reaches no AWS service. Every
route needs a random header whose SHA-256 is in the environment.
"""

import asyncio
import hashlib
import hmac
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any

_started = time.monotonic()

from fastapi import FastAPI, Header, Query, Request, Response  # noqa: E402
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse  # noqa: E402

import cordin.main  # noqa: E402, F401  (what the real function imports at a cold start)
from cordin.core.http_guard import HttpGuardMiddleware  # noqa: E402
from cordin.core.request_context import RequestContextMiddleware  # noqa: E402

IMPORT_SECONDS = round(time.monotonic() - _started, 2)


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"spike": event, **fields}), flush=True)


app = FastAPI()


@app.middleware("http")
async def only_the_spike(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    supplied = hashlib.sha256(request.headers.get("x-spike-token", "").encode()).hexdigest()
    if not hmac.compare_digest(supplied, os.environ["TOKEN_SHA256"]):
        return Response(status_code=404)
    return await call_next(request)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "import_seconds": IMPORT_SECONDS}


@app.get("/stream")
async def stream(
    label: str,
    events: int = 5,
    gap: float = 1.0,
    keepalive: float = 0.0,
) -> StreamingResponse:
    """`events` server-sent events, `gap` seconds apart; optional comments in between."""

    async def body() -> AsyncIterator[bytes]:
        sent, outcome = 0, "closed early"
        log("stream_started", label=label)
        try:
            for number in range(events):
                if number:
                    waited = 0.0
                    while waited < gap:
                        step = min(keepalive or gap, gap - waited)
                        await asyncio.sleep(step)
                        waited += step
                        if keepalive and waited < gap:
                            yield b": keep-alive\n\n"
                yield f"data: {number}\n\n".encode()
                sent += 1
            outcome = "completed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            # Cordin settles a run's budget here: does it still happen?
            log("stream_ended", label=label, sent=sent, outcome=outcome)

    return StreamingResponse(body(), media_type="text/event-stream")


@app.put("/v1/workspaces/{ws}/connectors/{connector}/documents/{name}")
async def upload(ws: str, connector: str, name: str, request: Request) -> dict[str, Any]:
    data = await request.body()
    return {"name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@app.get("/cookies")
def cookies() -> RedirectResponse:
    """What the sign-in callback does: a redirect that sets one cookie and clears another."""
    response = RedirectResponse("/health", status_code=303)
    response.set_cookie("__Host-one", "first", secure=True, httponly=True, path="/")
    response.delete_cookie("__Host-two", secure=True, httponly=True, path="/")
    return response


@app.delete("/nothing", status_code=204)
def nothing() -> None:
    return None


@app.post("/echo")
async def echo(
    request: Request,
    tag: Annotated[list[str] | None, Query()] = None,
    authorization: Annotated[str | None, Header()] = None,
    x_csrf_token: Annotated[str | None, Header()] = None,
    cookie: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    return JSONResponse(
        {
            "tags": tag,
            "authorization": authorization,
            "csrf": x_csrf_token,
            "cookie": cookie,
            "body": await request.json(),
            "path": request.url.path,
        },
        status_code=201,
    )


class LogArrivals:
    """Which requests reach the function, so log lines can be matched to them."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length", b"").decode()
        fields = {"method": scope["method"], "path": scope["path"], "length": length}

        async def noted(message: Any) -> None:
            if message["type"] == "http.response.start":
                log("answered", status=message["status"], **fields)
            await send(message)

        log("arrived", **fields)
        await self.app(scope, receive, noted)


# Outermost last, as in the real app.
app.add_middleware(HttpGuardMiddleware)
app.add_middleware(RequestContextMiddleware)
app.add_middleware(LogArrivals)
