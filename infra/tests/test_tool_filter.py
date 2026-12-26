"""The tool-filter interceptor's logic (Task 10c), without AWS."""

import base64
import importlib.util
import json
import logging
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


# ---------------------------------------------------------------------- Task 10d


def fan_out(levels: int, width: int) -> dict[str, Any]:
    """Each level's schema has `width` properties that all point to the next level, so
    expansion visits width**levels nodes while the document stays small."""
    schemas: dict[str, Any] = {
        f"L{i}": {
            "type": "object",
            "properties": {
                f"p{j}": {"$ref": f"#/components/schemas/L{i + 1}"} for j in range(width)
            },
        }
        for i in range(levels)
    }
    schemas[f"L{levels}"] = {"type": "object", "properties": {"x": {"type": "string"}}}
    return {
        "components": {"schemas": schemas},
        "paths": {
            "/a": {
                "get": {
                    "operationId": "getBomb",
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {"schema": {"$ref": "#/components/schemas/L0"}}
                            }
                        }
                    },
                }
            },
            "/b": {"get": {"operationId": "getRaw", "responses": {"200": {"description": "ok"}}}},
        },
    }


def test_a_schema_that_fans_out_is_cut_off_and_its_results_withheld() -> None:
    shapes = handler.operation_shapes(fan_out(levels=10, width=4))  # 4**10 nodes uncapped
    assert shapes["getBomb"] == handler.TOO_LARGE
    assert shapes["getRaw"] is None  # other operations of the target are unaffected

    event = response_event("r0123456789___getBomb", json.dumps({"p0": {"secret": 1}}))
    out = handler.on_response(event["mcp"], FakeShapes(shapes))
    result = out["mcp"]["transformedGatewayResponse"]["body"]["result"]
    assert result["isError"] is True
    assert "secret" not in json.dumps(result)


def test_a_modest_schema_stays_within_the_budget() -> None:
    assert handler.operation_shapes(fan_out(levels=3, width=4))["getBomb"] != handler.TOO_LARGE


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([{"login": "a", "email": "x"}, {"login": "b"}], [{"login": "a"}, {"login": "b"}]),
        ("a string where an object was declared", None),
        (42, None),
        (None, None),
    ],
)
def test_a_value_of_another_type_than_declared_is_not_passed_whole(
    value: Any, expected: Any
) -> None:
    assert handler.trim(value, SHAPES["getUser"]) == expected


def test_non_text_blocks_are_withheld() -> None:
    event = response_event("r0123456789___getUser", "{}")
    content = event["mcp"]["gatewayResponse"]["body"]["result"]["content"]
    content.append({"type": "resource", "resource": {"text": "x" * 50_000}})
    out = handler.on_response(event["mcp"], FakeShapes(SHAPES))
    blocks = out["mcp"]["transformedGatewayResponse"]["body"]["result"]["content"]
    assert blocks[1] == {"type": "text", "text": handler.NON_TEXT}


def test_a_long_gateway_error_message_is_cut_but_its_code_and_data_kept() -> None:
    error = {"code": -32042, "message": "m" * 50_000, "data": [{"url": "https://x"}]}
    event = response_event("r0123456789___getUser", "{}")
    event["mcp"]["gatewayResponse"]["body"] = {"jsonrpc": "2.0", "id": 3, "error": error}
    out = handler.on_response(event["mcp"], FakeShapes(SHAPES))
    sent = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert (sent["code"], sent["data"]) == (-32042, error["data"])
    assert len(sent["message"].encode()) < handler.MAX_RESULT_BYTES + 100


def test_requests_pass_the_body_only_and_never_short_circuit() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t"}}
    out = handler.on_request({"gatewayRequest": {"body": body}})
    # No headers: the harness's Baggage cannot be replaced anyway (Task 10c F55).
    assert out["mcp"] == {"transformedGatewayRequest": {"body": body}}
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


# ---------------------------------------------------------------------- reconnect (Task 10c2)


def jwt(payload: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(payload)}.c2lnbmF0dXJl"


class FakeTable:
    def __init__(self, items: dict[str, int] | None = None, fail: bool = False) -> None:
        self.items = dict(items or {})
        self.fail = fail
        self.deleted: list[str] = []

    def delete_item(self, **kw: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("throttled")
        key = kw["Key"]["pk"]["S"]
        self.deleted.append(key)
        expires = self.items.pop(key, None)
        return {} if expires is None else {"Attributes": {"expires_at": {"N": str(expires)}}}


def call_event(tool: str, token: str | None) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {}},
    }
    headers = {"Authorization": f"Bearer {token}"} if token else None
    request: dict[str, Any] = {"body": body}
    if headers:
        request["headers"] = headers
    return {"gatewayRequest": request, "gatewayResponse": None}


def forced(out: dict[str, Any]) -> bool:
    params = out["mcp"]["transformedGatewayRequest"]["body"]["params"]
    meta = params.get("_meta", {}).get(handler.CREDENTIAL_META, {})
    return bool(meta == {"oauthCredentialProvider": {"forceAuthentication": True}})


def flags(table: FakeTable, now: float = 1000.0) -> Any:  # handler.ReconnectFlags
    return handler.ReconnectFlags(table, "t", clock=lambda: now)


def test_a_reconnect_request_forces_authentication_once() -> None:
    table = FakeTable({"member-a#github": 1600})
    event = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-a"}))
    assert forced(handler.on_request(event, flags(table)))
    assert table.deleted == ["member-a#github"]
    assert not forced(handler.on_request(event, flags(table)))  # consumed


def test_other_members_and_connectors_are_not_forced() -> None:
    table = FakeTable({"member-a#github": 1600})
    other = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-b"}))
    assert not forced(handler.on_request(other, flags(table)))
    assert table.items == {"member-a#github": 1600}


def test_an_expired_request_is_consumed_without_forcing() -> None:
    table = FakeTable({"member-a#github": 999})
    event = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-a"}))
    assert not forced(handler.on_request(event, flags(table, now=1000.0)))
    assert table.items == {}


@pytest.mark.parametrize(
    "token",
    [None, "not-a-jwt", "a.b", f"x.{base64.urlsafe_b64encode(b'[1]').decode()}.y", jwt({})],
)
def test_without_a_readable_member_nothing_is_looked_up(token: str | None) -> None:
    table = FakeTable({"member-a#github": 1600})
    event = call_event("githubv2___getAuthenticatedUser", token)
    assert not forced(handler.on_request(event, flags(table)))
    assert table.deleted == []


def test_a_failed_lookup_passes_the_call_unchanged() -> None:
    event = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-a"}))
    out = handler.on_request(event, flags(FakeTable(fail=True)))
    assert out["mcp"]["transformedGatewayRequest"]["body"] == event["gatewayRequest"]["body"]


def test_only_tool_calls_are_considered() -> None:
    table = FakeTable({"member-a#github": 1600})
    event = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-a"}))
    event["gatewayRequest"]["body"] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    handler.on_request(event, flags(table))
    assert table.deleted == []


def test_existing_meta_is_kept() -> None:
    table = FakeTable({"member-a#github": 1600})
    event = call_event("githubv2___getAuthenticatedUser", jwt({"sub": "member-a"}))
    event["gatewayRequest"]["body"]["params"]["_meta"] = {"progressToken": 3}
    out = handler.on_request(event, flags(table))
    meta = out["mcp"]["transformedGatewayRequest"]["body"]["params"]["_meta"]
    assert meta["progressToken"] == 3
    assert forced(out)


def test_the_catalog_id_drops_the_version() -> None:
    assert handler.catalog_of("githubv2___getIssue") == "github"
    assert handler.catalog_of("githubv12___getIssue") == "github"


def test_requests_without_headers_never_touch_the_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared gateway passes no headers, so it never reads the reconnect table."""
    monkeypatch.setattr(handler, "_reconnect_flags", lambda: pytest.fail("looked up"))
    out = handler.lambda_handler({"mcp": call_event("r0123456789___getUser", None)}, None)
    assert not forced(out)


def test_tokens_and_headers_are_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    token = jwt({"sub": "member-a"})
    caplog.set_level(logging.DEBUG)
    for table in (FakeTable({"member-a#github": 1600}), FakeTable(fail=True)):
        handler.on_request(call_event("githubv2___getAuthenticatedUser", token), flags(table))
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert token not in logged
    assert "member-a" not in logged
    assert "Bearer" not in logged


def test_a_web_connector_result_is_capped_not_withheld() -> None:
    """A Lambda target (Task 11b) has no OpenAPI schema: its results are only capped."""

    class Control:
        def list_gateways(self, **_: Any) -> dict[str, Any]:
            return {"items": [{"gatewayId": "g1", "name": "cordin-dev-tools"}]}

        def list_gateway_targets(self, **_: Any) -> dict[str, Any]:
            return {"items": [{"name": "r0123456789", "targetId": "T1"}]}

        def get_gateway_target(self, **_: Any) -> dict[str, Any]:
            return {"targetConfiguration": {"mcp": {"lambda": {"lambdaArn": "a"}}}}

    shapes = handler.TargetShapes(Control(), frozenset({"cordin-dev-tools"}))
    event = response_event("r0123456789___fetch", "x" * 50_000)
    out = handler.on_response(event["mcp"], shapes)
    text = body_text(out)
    assert text.startswith("xxx")
    assert "response cut" in text


# ----------------------------------------------------------------- knowledge searches (Task 12)


class KnowledgeControl:
    def list_gateways(self, **_: Any) -> dict[str, Any]:
        return {"items": [{"gatewayId": "g1", "name": "cordin-dev-tools"}]}

    def list_gateway_targets(self, **_: Any) -> dict[str, Any]:
        return {"items": [{"name": "r0123456789", "targetId": "T1"}]}

    def get_gateway_target(self, **_: Any) -> dict[str, Any]:
        source = {"connectorId": "bedrock-knowledge-bases"}
        return {"targetConfiguration": {"mcp": {"connector": {"source": source}}}}


def knowledge_shapes() -> Any:
    return handler.TargetShapes(KnowledgeControl(), frozenset({"cordin-dev-tools"}))


LEAK = "arn:aws:bedrock:us-east-1:000000000000:knowledge-base/KB00000000"


def test_a_search_returns_only_passages_and_file_names() -> None:
    found = {
        "retrievalResults": [
            {
                "content": {"type": "TEXT", "text": "20 days"},
                "documentId": "x",
                "location": {"type": "CUSTOM", "customDocumentLocation": {"id": "leave.pdf"}},
                "score": 0.87654,
                "metadata": {"_data_source_id": "DSSECRET", "_excerpt_page_number": 2.0},
            }
        ]
    }
    event = response_event("r0123456789___Retrieve", json.dumps(found))

    out = handler.on_response(event["mcp"], knowledge_shapes())

    assert json.loads(body_text(out)) == {
        "results": [{"document": "leave.pdf", "text": "20 days", "score": 0.877, "page": 2}]
    }
    assert "DSSECRET" not in json.dumps(out)


def test_a_failed_search_hides_what_aws_said() -> None:
    event = response_event("r0123456789___Retrieve", f"not authorized on {LEAK}")
    event["mcp"]["gatewayResponse"]["body"]["result"]["isError"] = True

    out = handler.on_response(event["mcp"], knowledge_shapes())

    assert body_text(out) == handler.SEARCH_FAILED
    assert "000000000000" not in json.dumps(out)


def test_a_gateway_error_for_a_search_is_replaced_but_a_policy_refusal_is_kept() -> None:
    for code, expected in ((-32603, handler.SEARCH_FAILED), (-32002, f"denied: {LEAK}")):
        event = response_event("r0123456789___Retrieve", "x")
        event["mcp"]["gatewayResponse"]["body"] = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": code, "message": expected if code == -32002 else LEAK},
        }

        out = handler.on_response(event["mcp"], knowledge_shapes())

        error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
        assert error["message"] == expected


def test_a_search_result_that_is_not_understood_is_withheld() -> None:
    event = response_event("r0123456789___Retrieve", f"unexpected {LEAK}")

    out = handler.on_response(event["mcp"], knowledge_shapes())

    assert body_text(out) == handler.WITHHELD
