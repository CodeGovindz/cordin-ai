"""Gateway interceptor for Cordin's tool gateways (Task 10c, ADR-0004c).

RESPONSE: a tool result keeps only the fields its operation's OpenAPI response schema
declares (the `200` JSON schema, `$ref`s resolved), then is capped at MAX_RESULT_BYTES.
An operation without a declared schema is only capped. The schema comes from the gateway
target itself (`GetGatewayTarget`); targets are never changed, so it is cached for the
life of the function.

REQUEST: passes the request on unchanged, except for one header: `baggage` is set to a
fixed value. The gateway forwards it only to targets that allowlist `baggage`, where it
replaces the harness's Baggage, which holds the AWS account and session IDs (findings
F40). Never returns a response from REQUEST: that would skip the policy engine.

Fails closed: if a result cannot be checked, the caller gets a tool error instead of the
unchecked result. Tool arguments and results are never logged.
"""

import json
import logging
import os
from collections.abc import Callable, Iterator
from typing import Any, Final

logger = logging.getLogger()
logger.setLevel(logging.INFO)

Shape = Any  # True (keep), dict[str, Shape] (keep these keys), list[Shape] (each item)
KEEP: Final = True
MAX_DEPTH: Final = 12
MAX_RESULT_BYTES: Final = int(os.environ.get("MAX_RESULT_BYTES", "20000"))
GATEWAY_NAMES: Final = frozenset(
    n.strip() for n in os.environ.get("GATEWAY_NAMES", "").split(",") if n.strip()
)
NEUTRAL_BAGGAGE: Final = os.environ.get("NEUTRAL_BAGGAGE", "cordin=1")
WITHHELD: Final = "Cordin could not check this tool's response, so it was withheld."


# ---------------------------------------------------------------------- shapes


def _resolve(ref: str, document: dict[str, Any]) -> Any:
    node: Any = document
    for part in ref.removeprefix("#/").split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _merge(a: Shape, b: Shape) -> Shape:
    if a is KEEP or b is KEEP:
        return KEEP
    if isinstance(a, dict) and isinstance(b, dict):
        merged = dict(a)
        for key, value in b.items():
            merged[key] = _merge(merged[key], value) if key in merged else value
        return merged
    if isinstance(a, list) and isinstance(b, list):
        return [_merge(a[0], b[0])]
    return KEEP


def shape_of(schema: Any, document: dict[str, Any], depth: int = 0) -> Shape:
    """What a response schema declares. Undeclared object properties are dropped; an
    object without `properties` is kept whole (it declares no field list)."""
    if depth > MAX_DEPTH or not isinstance(schema, dict):
        return KEEP
    if "$ref" in schema:
        return shape_of(_resolve(str(schema["$ref"]), document), document, depth + 1)
    shape: Shape | None = None
    for combinator in ("allOf", "anyOf", "oneOf"):
        for part in schema.get(combinator) or []:
            found = shape_of(part, document, depth + 1)
            shape = found if shape is None else _merge(shape, found)
    own: Shape | None = None
    if "properties" in schema and isinstance(schema["properties"], dict):
        own = {
            name: shape_of(sub, document, depth + 1) for name, sub in schema["properties"].items()
        }
    elif schema.get("type") == "array" or "items" in schema:
        own = [shape_of(schema.get("items"), document, depth + 1)]
    if own is not None:
        shape = own if shape is None else _merge(shape, own)
    return KEEP if shape is None else shape


def trim(value: Any, shape: Shape) -> Any:
    if shape is KEEP:
        return value
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return value
        return {k: trim(v, shape[k]) for k, v in value.items() if k in shape}
    if isinstance(shape, list):
        if isinstance(value, list):
            return [trim(v, shape[0]) for v in value]
        return trim(value, shape[0])
    return value


def response_schema(operation: dict[str, Any]) -> Any | None:
    responses = operation.get("responses") or {}
    for status in ("200", "201", "2XX", "default"):
        content = (responses.get(status) or {}).get("content") or {}
        for media, body in content.items():
            json_media = media.split(";")[0].strip().endswith("json")
            if json_media and isinstance(body, dict) and "schema" in body:
                return body["schema"]
    return None


def operation_shapes(document: dict[str, Any]) -> dict[str, Shape | None]:
    """operationId -> its declared shape, or None (no schema: cap only)."""
    shapes: dict[str, Shape | None] = {}
    for item in (document.get("paths") or {}).values():
        if not isinstance(item, dict):
            continue
        for method in ("get", "put", "post", "delete", "patch"):
            op = item.get(method)
            if isinstance(op, dict) and isinstance(op.get("operationId"), str):
                schema = response_schema(op)
                shapes[op["operationId"]] = None if schema is None else shape_of(schema, document)
    return shapes


# ---------------------------------------------------------------------- AWS lookups


class TargetShapes:
    """Shapes per gateway target, found by the target's never-reused name."""

    def __init__(self, control: Any, gateway_names: frozenset[str]) -> None:
        self._control = control
        self._names = gateway_names
        self._gateways: list[str] | None = None
        self._cache: dict[str, dict[str, Shape | None]] = {}

    def _pages(self, call: Callable[..., Any], key: str, **kw: Any) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = call(**kw, **({"nextToken": token} if token else {}))
            yield from page.get(key, [])
            token = page.get("nextToken")
            if not token:
                return

    def _gateway_ids(self) -> list[str]:
        if self._gateways is None:
            self._gateways = [
                str(g["gatewayId"])
                for g in self._pages(self._control.list_gateways, "items")
                if g.get("name") in self._names
            ]
        return self._gateways

    def for_target(self, target_name: str) -> dict[str, Shape | None] | None:
        if target_name in self._cache:
            return self._cache[target_name]
        for gateway_id in self._gateway_ids():
            for target in self._pages(
                self._control.list_gateway_targets, "items", gatewayIdentifier=gateway_id
            ):
                if target.get("name") != target_name:
                    continue
                full = self._control.get_gateway_target(
                    gatewayIdentifier=gateway_id, targetId=target["targetId"]
                )
                payload = (
                    full.get("targetConfiguration", {})
                    .get("mcp", {})
                    .get("openApiSchema", {})
                    .get("inlinePayload")
                )
                shapes = operation_shapes(json.loads(payload)) if payload else {}
                self._cache[target_name] = shapes
                return shapes
        return None


# ---------------------------------------------------------------------- results


def cap(text: str, limit: int = MAX_RESULT_BYTES) -> str:
    raw = text.encode()
    if len(raw) <= limit:
        return text
    kept = raw[:limit].decode(errors="ignore")
    return f"{kept}\n[Cordin: response cut at {limit} bytes of {len(raw)}]"


def filter_result(result: dict[str, Any], shape: Shape | None) -> dict[str, Any]:
    """The tool result with each JSON text block trimmed to `shape`, and capped."""
    out = dict(result)
    blocks = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text", ""))
            if shape is not None:
                try:
                    parsed = json.loads(text)
                except ValueError:
                    pass
                else:
                    text = json.dumps(trim(parsed, shape), separators=(",", ":"))
            blocks.append({**block, "text": cap(text)})
        else:
            blocks.append(block)
    out["content"] = blocks
    if "structuredContent" in out:
        structured = out["structuredContent"]
        trimmed = trim(structured, shape) if shape is not None else structured
        if len(json.dumps(trimmed).encode()) > MAX_RESULT_BYTES:
            del out["structuredContent"]  # the capped text block carries it
        else:
            out["structuredContent"] = trimmed
    return out


def withheld(result: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": WITHHELD}], "isError": True} | (
        {"_meta": result["_meta"]} if "_meta" in result else {}
    )


# ---------------------------------------------------------------------- handler

_shapes: TargetShapes | None = None


def _target_shapes() -> TargetShapes:
    global _shapes
    if _shapes is None:
        import boto3  # type: ignore[import-not-found]  # in the Lambda runtime, not infra's venv

        _shapes = TargetShapes(boto3.client("bedrock-agentcore-control"), GATEWAY_NAMES)
    return _shapes


def on_request(mcp: dict[str, Any]) -> dict[str, Any]:
    request = {"body": mcp["gatewayRequest"]["body"]}
    if NEUTRAL_BAGGAGE:
        request["headers"] = {"baggage": NEUTRAL_BAGGAGE}
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": request}}


def on_response(mcp: dict[str, Any], shapes: TargetShapes) -> dict[str, Any]:
    response = mcp["gatewayResponse"]
    body = response.get("body")
    request = mcp.get("gatewayRequest", {}).get("body") or {}
    out: dict[str, Any] = {}
    if "statusCode" in response:
        out["statusCode"] = response["statusCode"]
    if "headers" in response:
        out["headers"] = response["headers"]
    is_call = isinstance(request, dict) and request.get("method") == "tools/call"
    if is_call and isinstance(body, dict) and isinstance(body.get("result"), dict):
        result = body["result"]
        tool = str((request.get("params") or {}).get("name", ""))
        target, _, operation = tool.partition("___")
        try:
            by_operation = shapes.for_target(target)
            if by_operation is None:
                raise LookupError("unknown target")
            body = {**body, "result": filter_result(result, by_operation.get(operation))}
        except Exception as exc:  # noqa: BLE001 (fail closed on anything, without logging the result)
            logger.error("tool result withheld", extra={"tool": tool, "error": type(exc).__name__})
            body = {**body, "result": withheld(result)}
    out["body"] = body
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": out}}


def lambda_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    mcp = event["mcp"]
    # REQUEST events carry `"gatewayResponse": null` (Task 10c F53; the guide says the field
    # is absent), so the value decides, not the key.
    if mcp.get("gatewayResponse") is not None:
        return on_response(mcp, _target_shapes())
    return on_request(mcp)
