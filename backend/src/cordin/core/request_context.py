"""Per-request correlation ID, carried in a context variable and on ``scope["state"]``.

The middleware is pure ASGI rather than Starlette's ``BaseHTTPMiddleware`` because
later tasks stream responses (Server-Sent Events), and pure ASGI middleware passes
streaming bodies and context variables through without buffering.
"""

import logging
import re
import time
import uuid
from contextvars import ContextVar
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER: Final = "x-request-id"

# Client-supplied IDs are untrusted. Accept only a short, log-safe token so a caller
# cannot inject newlines or control characters into our logs.
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,128}$")

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

_access_logger = logging.getLogger("cordin.access")


def current_request_id() -> str | None:
    return _request_id.get()


def _resolve_request_id(scope: Scope) -> str:
    headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
    for name, value in headers:
        if name == REQUEST_ID_HEADER.encode("latin-1"):
            candidate = value.decode("latin-1")
            if _SAFE_REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """Assigns a request ID, echoes it in the response, and writes one access log line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _resolve_request_id(scope)
        # scope["state"] backs request.state, which the outermost server-error
        # handler can read even after this middleware has unwound.
        scope.setdefault("state", {})["request_id"] = request_id
        token = _request_id.set(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                # Replace rather than append: error handlers also set this header
                # (the server-error path runs outside this middleware and needs it).
                header_name = REQUEST_ID_HEADER.encode("latin-1")
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != header_name
                ]
                headers.append((header_name, request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            _access_logger.info(
                "request completed",
                extra={
                    "http_method": scope["method"],
                    "http_path": scope["path"],
                    "http_status": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            _request_id.reset(token)
