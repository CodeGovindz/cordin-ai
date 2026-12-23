"""The tool-filter interceptor's logic (Task 10c), without AWS."""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[1] / "lambda" / "tool_filter" / "handler.py"
_spec = importlib.util.spec_from_file_location("tool_filter_handler", _PATH)
assert _spec is not None
assert _spec.loader is not None
handler = importlib.util.module_from_spec(_spec)
sys.modules["tool_filter_handler"] = handler
_spec.loader.exec_module(handler)

DOC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "servers": [{"url": "https://api.example.com"}],
    "components": {
        "schemas": {
            "User": {
                "type": "object",
                "properties": {"login": {"type": "string"}, "name": {"type": "string"}},
            },
            "Issue": {
                "allOf": [
                    {"type": "object", "properties": {"number": {"type": "integer"}}},
                    {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "user": {"$ref": "#/components/schemas/User"},
                        },
                    },
                ]
            },
        }
    },
    "paths": {
        "/user": {
            "get": {
                "operationId": "getUser",
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/User"}}
                        },
                    }
                },
            }
        },
        "/issues": {
            "get": {
                "operationId": "listIssues",
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {
                            "application/json; charset=utf-8": {
                                "schema": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Issue"},
                                }
                            }
                        },
                    }
                },
            }
        },
        "/raw": {"get": {"operationId": "getRaw", "responses": {"200": {"description": "ok"}}}},
        "/free": {
            "get": {
                "operationId": "getFree",
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
    },
}
SHAPES = handler.operation_shapes(DOC)


def test_declared_fields_are_kept_and_others_dropped() -> None:
    profile = {"login": "octocat", "name": "Mona", "plan": {"private_repos": 9}, "email": "x@y"}
    assert handler.trim(profile, SHAPES["getUser"]) == {"login": "octocat", "name": "Mona"}


def test_arrays_refs_and_all_of_are_followed() -> None:
    issues = [
        {"number": 1, "title": "Bug", "body": "secret", "user": {"login": "a", "id": 5}},
        {"number": 2, "title": "Ask", "labels": ["x"]},
    ]
    assert handler.trim(issues, SHAPES["listIssues"]) == [
        {"number": 1, "title": "Bug", "user": {"login": "a"}},
        {"number": 2, "title": "Ask"},
    ]


def test_operations_without_a_schema_or_field_list_are_only_capped() -> None:
    assert SHAPES["getRaw"] is None
    assert SHAPES["getFree"] is handler.KEEP


def test_large_results_are_capped() -> None:
    text = "x" * (handler.MAX_RESULT_BYTES + 500)
    capped = handler.cap(text)
    assert capped.startswith("x" * 100)
    assert len(capped.encode()) < handler.MAX_RESULT_BYTES + 100
    assert "response cut" in capped


class FakeShapes:
    def __init__(self, shapes: dict[str, Any] | None, fail: bool = False) -> None:
        self.shapes, self.fail = shapes, fail

    def for_target(self, target: str) -> Any:
        if self.fail:
            raise RuntimeError("AccessDenied")
        return self.shapes if target == "r0123456789" else None


def response_event(tool: str, text: str, **result: Any) -> dict[str, Any]:
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "gatewayRequest": {
                "body": {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": {}},
                }
            },
            "gatewayResponse": {
                "statusCode": 200,
                "body": {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {"content": [{"type": "text", "text": text}], **result},
                },
            },
        },
    }


def body_text(out: dict[str, Any]) -> str:
    response = out["mcp"]["transformedGatewayResponse"]
    assert response["statusCode"] == 200
    return str(response["body"]["result"]["content"][0]["text"])


def test_a_tool_result_is_trimmed() -> None:
    event = response_event("r0123456789___getUser", json.dumps({"login": "a", "plan": "pro"}))
    out = handler.on_response(event["mcp"], FakeShapes(SHAPES))
    assert json.loads(body_text(out)) == {"login": "a"}
    assert out["interceptorOutputVersion"] == "1.0"


def test_structured_content_is_trimmed_too() -> None:
    event = response_event(
        "r0123456789___getUser", "{}", structuredContent={"login": "a", "plan": "pro"}
    )
    out = handler.on_response(event["mcp"], FakeShapes(SHAPES))
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"]["structuredContent"] == {
        "login": "a"
    }


@pytest.mark.parametrize(
    ("tool", "shapes"),
    [
        ("rffffffffff___getUser", FakeShapes(SHAPES)),  # a target we cannot find
        ("r0123456789___getUser", FakeShapes(SHAPES, fail=True)),  # AWS lookup fails
    ],
)
def test_unchecked_results_are_withheld(tool: str, shapes: FakeShapes) -> None:
    event = response_event(tool, json.dumps({"login": "a", "plan": "pro"}))
    out = handler.on_response(event["mcp"], shapes)
    result = out["mcp"]["transformedGatewayResponse"]["body"]["result"]
    assert result["isError"] is True
    assert "plan" not in json.dumps(result)


def test_errors_and_other_methods_pass_unchanged() -> None:
    consent = {"jsonrpc": "2.0", "id": 3, "error": {"code": -32042, "message": "more info"}}
    event = response_event("r0123456789___getUser", "{}")
    event["mcp"]["gatewayResponse"]["body"] = consent
    out = handler.on_response(event["mcp"], FakeShapes(None, fail=True))
    assert out["mcp"]["transformedGatewayResponse"]["body"] == consent

    listing = response_event("x", "{}")
    listing["mcp"]["gatewayRequest"]["body"] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    listing["mcp"]["gatewayResponse"]["body"] = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": [1]},
    }
    out = handler.on_response(listing["mcp"], FakeShapes(None, fail=True))
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"] == {"tools": [1]}


def test_requests_pass_with_only_a_neutral_baggage_and_never_short_circuit() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t"}}
    out = handler.on_request({"gatewayRequest": {"body": body}})
    assert out["mcp"] == {
        "transformedGatewayRequest": {"body": body, "headers": {"baggage": "cordin=1"}}
    }
    assert "transformedGatewayResponse" not in out["mcp"]


@pytest.mark.parametrize("extra", [{}, {"gatewayResponse": None}])
def test_request_events_are_routed_as_requests_with_or_without_a_null_response(
    extra: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live gateway sends `"gatewayResponse": null` on REQUEST (Task 10c F53)."""
    monkeypatch.setattr(handler, "_target_shapes", lambda: pytest.fail("not a response"))
    body = {"jsonrpc": "2.0", "id": 0, "method": "initialize"}
    event = {"interceptorInputVersion": "1.0", "mcp": {"gatewayRequest": {"body": body}, **extra}}
    out = handler.lambda_handler(event, None)
    assert out["mcp"]["transformedGatewayRequest"]["body"] == body


def test_response_events_are_routed_as_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handler, "_target_shapes", lambda: FakeShapes(SHAPES))
    event = response_event("r0123456789___getUser", json.dumps({"login": "a", "plan": "pro"}))
    assert json.loads(body_text(handler.lambda_handler(event, None))) == {"login": "a"}


def test_target_shapes_are_found_by_name_and_cached() -> None:
    calls: list[str] = []

    class Control:
        def list_gateways(self, **_: Any) -> dict[str, Any]:
            calls.append("list_gateways")
            return {
                "items": [
                    {"gatewayId": "g1", "name": "cordin-dev-tools"},
                    {"gatewayId": "x", "name": "other"},
                ]
            }

        def list_gateway_targets(self, gatewayIdentifier: str, **_: Any) -> dict[str, Any]:  # noqa: N803
            assert gatewayIdentifier == "g1"
            calls.append("list_targets")
            return {"items": [{"name": "r0123456789", "targetId": "T1"}]}

        def get_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:  # noqa: N803
            calls.append("get_target")
            return {
                "targetConfiguration": {
                    "mcp": {"openApiSchema": {"inlinePayload": json.dumps(DOC)}}
                }
            }

    shapes = handler.TargetShapes(Control(), frozenset({"cordin-dev-tools"}))
    first = shapes.for_target("r0123456789")
    again = shapes.for_target("r0123456789")
    assert first == again == SHAPES
    assert calls == ["list_gateways", "list_targets", "get_target"]
