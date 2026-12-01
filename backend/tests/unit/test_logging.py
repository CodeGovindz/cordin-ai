import json
import logging

import pytest
from fastapi.testclient import TestClient

from cordin.core.logging import JsonFormatter, RequestIdFilter


def _access_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "cordin.access"]


def test_access_log_line_has_request_fields(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="cordin.access"):
        response = client.get("/health", headers={"x-request-id": "trace-0001-abcd"})

    [record] = _access_records(caplog)
    line = json.loads(JsonFormatter().format(record))
    assert line["message"] == "request completed"
    assert line["http_method"] == "GET"
    assert line["http_path"] == "/health"
    assert line["http_status"] == response.status_code == 200
    assert line["request_id"] == "trace-0001-abcd"
    assert isinstance(line["duration_ms"], float)


def test_formatter_outputs_one_json_object_per_line() -> None:
    record = logging.LogRecord(
        "cordin.test", logging.WARNING, __file__, 1, "multi\nline", None, None
    )
    RequestIdFilter().filter(record)

    output = JsonFormatter().format(record)

    assert "\n" not in output
    assert json.loads(output)["message"] == "multi\nline"


def test_formatter_drops_ansi_color_duplicate() -> None:
    record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "started", None, None)
    record.color_message = "\x1b[36mstarted\x1b[0m"

    assert "color_message" not in json.loads(JsonFormatter().format(record))
