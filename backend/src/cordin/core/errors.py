"""One error shape for every failure the API returns.

    {"error": {"code": "...", "message": "...", "request_id": "...", "details": [...]}}

``code`` is a stable, machine-readable string clients can branch on. ``message`` is
for humans and may change. Internal details (stack traces, AWS error text) are logged,
never returned.
"""

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from cordin.core.http_guard import SECURITY_HEADERS
from cordin.core.request_context import REQUEST_ID_HEADER

logger = logging.getLogger("cordin.errors")


class ErrorDetail(BaseModel):
    field: str | None = None
    issue: str


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str | None
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    error: ErrorBody


class AppError(Exception):
    """Base class for expected, client-facing errors raised by our own code."""

    status_code: int = HTTPStatus.BAD_REQUEST
    code: str = "bad_request"

    def __init__(
        self,
        message: str,
        *,
        details: list[ErrorDetail] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or []
        self.headers = dict(headers or {})


class TooManyRequestsError(AppError):
    status_code = HTTPStatus.TOO_MANY_REQUESTS
    code = "rate_limited"


class ServiceBusyError(AppError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "busy"


class NotFoundError(AppError):
    status_code = HTTPStatus.NOT_FOUND
    code = "not_found"


class ConflictError(AppError):
    status_code = HTTPStatus.CONFLICT
    code = "conflict"


class UnauthenticatedError(AppError):
    status_code = HTTPStatus.UNAUTHORIZED
    code = "unauthenticated"


class ForbiddenError(AppError):
    """Signed in, but the caller's role does not allow this."""

    status_code = HTTPStatus.FORBIDDEN
    code = "forbidden"


class PreconditionFailedError(AppError):
    """The resource changed since the client read it (If-Match did not match)."""

    status_code = HTTPStatus.PRECONDITION_FAILED
    code = "precondition_failed"


class PreconditionRequiredError(AppError):
    """An update was sent without If-Match, which would risk a lost update."""

    status_code = HTTPStatus.PRECONDITION_REQUIRED
    code = "precondition_required"


# Stable codes for errors raised by the framework rather than by our code.
_HTTP_STATUS_CODES: dict[int, str] = {
    HTTPStatus.BAD_REQUEST: "bad_request",
    HTTPStatus.UNAUTHORIZED: "unauthenticated",
    HTTPStatus.FORBIDDEN: "forbidden",
    HTTPStatus.NOT_FOUND: "not_found",
    HTTPStatus.METHOD_NOT_ALLOWED: "method_not_allowed",
    HTTPStatus.CONFLICT: "conflict",
    HTTPStatus.PRECONDITION_FAILED: "precondition_failed",
    HTTPStatus.PRECONDITION_REQUIRED: "precondition_required",
    HTTPStatus.TOO_MANY_REQUESTS: "rate_limited",
}


def _request_id(request: Request) -> str | None:
    value: Any = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else None


def _respond(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: list[ErrorDetail] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = _request_id(request)
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, request_id=request_id, details=details or [])
    )
    response_headers = dict(headers or {})
    # The server-error handler runs outside HttpGuardMiddleware, so it adds these itself.
    for name, value in SECURITY_HEADERS.items():
        response_headers.setdefault(name, value)
    if request_id is not None:
        # The server-error handler runs outside the request-context middleware,
        # so it must attach the header itself.
        response_headers.setdefault(REQUEST_ID_HEADER, request_id)
    return JSONResponse(
        status_code=status_code, content=body.model_dump(mode="json"), headers=response_headers
    )


async def _handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    # Starlette dispatches by exception type, so the cast reflects the registration below.
    err = cast(AppError, exc)
    return _respond(request, err.status_code, err.code, err.message, err.details, err.headers)


async def _handle_http_error(request: Request, exc: Exception) -> JSONResponse:
    err = cast(StarletteHTTPException, exc)
    code = _HTTP_STATUS_CODES.get(err.status_code, "http_error")
    message = err.detail if isinstance(err.detail, str) else HTTPStatus(err.status_code).phrase
    return _respond(request, err.status_code, code, message, headers=err.headers)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    err = cast(RequestValidationError, exc)
    details = [
        ErrorDetail(
            field=".".join(str(part) for part in e.get("loc", ())) or None,
            issue=str(e.get("msg", "invalid value")),
        )
        for e in err.errors()
    ]
    return _respond(
        request, HTTPStatus.UNPROCESSABLE_ENTITY, "validation_error", "Request is invalid.", details
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # Last-resort handler: record the full exception for us, return nothing internal.
    logger.error(
        "unhandled exception",
        exc_info=exc,
        extra={"request_id": _request_id(request)},
    )
    return _respond(
        request,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "internal_error",
        "An unexpected error occurred.",
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
