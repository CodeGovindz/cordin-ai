"""Request size limit and security headers for every HTTP response (Task 10d).

- **Size:** FastAPI reads and parses a JSON body before any dependency runs, so without a
  limit an anonymous caller could make the server buffer and parse a body of any size.
  This middleware reads the body first and refuses one over `MAX_BODY_BYTES` with 413,
  before the application sees it. The largest JSON body is a connector upload (its
  canonical schema is capped at 100 KB; the upload itself may be indented). Only a
  knowledge document upload may be larger (Task 12).
- **Refused bodies are read first:** the 413 goes out only after the rest of the body has
  been read and discarded, up to `MAX_DISCARD_BYTES`. Answering and closing while the
  sender is still writing resets the connection, and behind the Lambda Web Adapter the
  caller then got 502 instead of 413 (Task 15b spike).
- **Headers:** the API serves JSON and Server-Sent Events only, so nothing may be framed,
  sniffed or loaded from it, and responses are not cached unless a route says so.

Pure ASGI, like `request_context`, so streamed responses pass through unbuffered.
"""

import json
import re
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES: Final = 256 * 1024
MAX_UPLOAD_BYTES: Final = 4 * 1024 * 1024  # domain/knowledge.MAX_DOCUMENT_BYTES
MAX_DISCARD_BYTES: Final = 10 * 1024 * 1024  # API Gateway's own request limit
_UPLOAD_PATH: Final = re.compile(r"^/v1/workspaces/[^/]+/connectors/[^/]+/documents/[^/]+$")

SECURITY_HEADERS: Final[dict[str, str]] = {
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "cache-control": "no-store",
}
# Swagger UI loads its scripts and styles from a CDN; it exists only when docs are on.
_DOCS_PATHS: Final = frozenset({"/docs", "/docs/oauth2-redirect"})


def with_security_headers(
    path: str, headers: list[tuple[bytes, bytes]]
) -> list[tuple[bytes, bytes]]:
    """Add each security header the response does not already set."""
    present = {k.lower() for k, _ in headers}
    added = [
        (name.encode("latin-1"), value.encode("latin-1"))
        for name, value in SECURITY_HEADERS.items()
        if name.encode("latin-1") not in present
        and not (path in _DOCS_PATHS and name == "content-security-policy")
    ]
    return [*headers, *added]


class _TooLargeError(Exception):
    def __init__(self, limit: int, *, read: int = 0, more: bool = True) -> None:
        super().__init__(limit)
        self.limit = limit
        self.read = read  # body bytes already received
        self.more = more  # whether the sender has more to send


class HttpGuardMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))

        async def send_guarded(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = with_security_headers(path, list(message.get("headers", [])))
            await send(message)

        upload = scope.get("method") == "PUT" and _UPLOAD_PATH.fullmatch(path)
        limit = max(self.max, MAX_UPLOAD_BYTES) if upload else self.max
        try:
            body = await self._read_body(scope, receive, limit)
        except _TooLargeError as exc:
            drained = await self._discard(receive, exc.read, exc.more)
            await self._refuse(scope, send_guarded, exc.limit, close=not drained)
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()  # later calls wait for the disconnect, as before

        await self.app(scope, replay, send_guarded)

    async def _read_body(self, scope: Scope, receive: Receive, limit: int) -> bytes:
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        raise _TooLargeError(limit)
                except ValueError:
                    pass  # the server rejects a malformed length itself
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break  # the client went away; the app sees an empty body
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                raise _TooLargeError(limit, read=size, more=message.get("more_body", False))
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    async def _discard(self, receive: Receive, read: int, more: bool) -> bool:
        """Take the rest of a refused body off the connection, keeping none of it.
        False: there is too much, and the rest stays unread."""
        while more:
            if read > MAX_DISCARD_BYTES:
                return False
            message = await receive()
            if message["type"] != "http.request":
                break  # the client went away
            read += len(message.get("body", b""))
            more = message.get("more_body", False)
        return True

    async def _refuse(self, scope: Scope, send: Send, limit: int, *, close: bool) -> None:
        request_id = scope.get("state", {}).get("request_id")
        body = json.dumps(
            {
                "error": {
                    "code": "request_too_large",
                    "message": f"The request body is larger than {limit} bytes.",
                    "request_id": request_id,
                    "details": [],
                }
            }
        ).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if close:
            headers.append((b"connection", b"close"))
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})
