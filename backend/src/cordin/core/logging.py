"""Structured JSON logging to stdout.

Each record is one JSON object per line, which CloudWatch Logs Insights can query
directly. Never pass tokens, secrets or user content in log fields.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Final

from cordin.core.request_context import current_request_id

# Attributes every LogRecord has; anything else on a record came from `extra=`.
# uvicorn adds `color_message` (the same text with ANSI colour codes), which is
# noise in JSON output.
_EXCLUDED_ATTRS: Final = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", None, None)).keys()
    | {"message", "asctime", "taskName", "color_message"}
)


_PAYLOAD_LOGGERS: Final = (
    "boto3",
    "botocore",
    "s3transfer",
    "urllib3",
    "httpx2",
    "httpcore",
    "awscrt",
    "strands",
)


class RequestIdFilter(logging.Filter):
    """Adds the current request ID unless the caller already supplied one."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "request_id", None) is None:
            record.request_id = current_request_id()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _EXCLUDED_ATTRS and value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str) -> None:
    """Route all logging (ours and uvicorn's) through one JSON handler. Idempotent."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # uvicorn installs its own handlers; send its records to the root handler instead.
    # Its access log is replaced by cordin.access, which includes the request ID.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    # SDK and HTTP-client loggers print request and response bodies at DEBUG (botocore:
    # DynamoDB items holding session tokens) and URLs at INFO (httpx2). They are capped at
    # WARNING whatever the app's level, so a debug setting can never write a secret.
    for name in _PAYLOAD_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
