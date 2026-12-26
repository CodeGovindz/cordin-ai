"""Gateway interceptor for Cordin's tool gateways (Task 10c, ADR-0004c).

RESPONSE: a tool result keeps only the fields its operation's OpenAPI response schema
declares (the `200` JSON schema, `$ref`s resolved), then is capped at MAX_RESULT_BYTES.
An operation without a declared schema is only capped. The schema comes from the gateway
target itself (`GetGatewayTarget`); targets are never changed, so it is cached for the
life of the function.

REQUEST: passes the request body on and sets no headers. (A neutral `baggage` was
dropped in Task 10d: the gateway merges it with the harness's, so it hid nothing, F55.)
Never returns a response from REQUEST: that would skip the policy engine.

Reconnect (Task 10c2): the per-user gateway passes request headers. If the calling
member asked Cordin to reconnect a catalog connector (a one-use flag in RECONNECT_TABLE),
their next tool call of it gets `forceAuthentication`, so AgentCore drops the stored
token and returns a consent link. The member is the bearer token's `sub`; the token and
headers are never logged.

Knowledge connector targets (Task 12): a search returns only each passage, its file
name, score and page. Any error is replaced, because AWS's messages name the account and
the knowledge base (F83).

Fails closed: if a result cannot be checked, the caller gets a tool error instead of the
unchecked result. Tool arguments and results are never logged.
"""

import base64
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from typing import Any, Final

logger = logging.getLogger()
logger.setLevel(logging.INFO)

Shape = Any  # True (keep), dict[str, Shape] (keep these keys), list[Shape] (each item)
KEEP: Final = True
MAX_DEPTH: Final = 12
# `$ref`s can fan out at every level, so depth alone does not bound the work; one
# owner's schema must not tie up the shared function (Task 10d).
MAX_SHAPE_NODES: Final = 5000
TOO_LARGE: Final = "too-large"  # an operation whose shape exceeded the budget: withheld
KNOWLEDGE: Final = "knowledge"  # a knowledge search (Task 12)
KNOWLEDGE_SOURCE: Final = "bedrock-knowledge-bases"
SEARCH_FAILED: Final = "Cordin could not search this knowledge connector."
# The gateway's own refusal (Cedar): safe to show, and says why.
POLICY_DENIED: Final = -32002
NON_TEXT: Final = "[Cordin: a non-text block was withheld]"
MAX_RESULT_BYTES: Final = int(os.environ.get("MAX_RESULT_BYTES", "20000"))
GATEWAY_NAMES: Final = frozenset(
    n.strip() for n in os.environ.get("GATEWAY_NAMES", "").split(",") if n.strip()
)
WITHHELD: Final = "Cordin could not check this tool's response, so it was withheld."
# Task 10c2: a member's reconnect request, set by the backend and consumed here.
RECONNECT_TABLE: Final = os.environ.get("RECONNECT_TABLE", "")
CREDENTIAL_META: Final = "aws.bedrock-agentcore.gateway/credentialProviderConfiguration"
_VERSION_SUFFIX: Final = re.compile(r"v\d+$")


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


class ShapeTooLargeError(Exception):
    pass


class _Budget:
    def __init__(self, nodes: int) -> None:
        self.left = nodes

    def spend(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise ShapeTooLargeError


def shape_of(
    schema: Any, document: dict[str, Any], depth: int = 0, budget: _Budget | None = None
) -> Shape:
    """What a response schema declares. Undeclared object properties are dropped; an
    object without `properties` is kept whole (it declares no field list). Raises
    ShapeTooLargeError after MAX_SHAPE_NODES schema nodes."""
    budget = budget or _Budget(MAX_SHAPE_NODES)
    budget.spend()
    if depth > MAX_DEPTH or not isinstance(schema, dict):
        return KEEP
    if "$ref" in schema:
        return shape_of(_resolve(str(schema["$ref"]), document), document, depth + 1, budget)
    shape: Shape | None = None
    for combinator in ("allOf", "anyOf", "oneOf"):
        for part in schema.get(combinator) or []:
            found = shape_of(part, document, depth + 1, budget)
            shape = found if shape is None else _merge(shape, found)
    own: Shape | None = None
    if "properties" in schema and isinstance(schema["properties"], dict):
        own = {
            name: shape_of(sub, document, depth + 1, budget)
            for name, sub in schema["properties"].items()
        }
    elif schema.get("type") == "array" or "items" in schema:
        own = [shape_of(schema.get("items"), document, depth + 1, budget)]
    if own is not None:
        shape = own if shape is None else _merge(shape, own)
    return KEEP if shape is None else shape


def trim(value: Any, shape: Shape) -> Any:
    if shape is KEEP:
        return value
    if isinstance(shape, dict):
        if isinstance(value, dict):
            return {k: trim(v, shape[k]) for k, v in value.items() if k in shape}
        if isinstance(value, list):  # an array where an object was declared: each item
            return [trim(v, shape) for v in value]
        return None  # a scalar where an object was declared is not passed on (Task 10d)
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
                try:
                    shape = None if schema is None else shape_of(schema, document)
                except ShapeTooLargeError:
                    shape = TOO_LARGE
                shapes[op["operationId"]] = shape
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
                mcp = full.get("targetConfiguration", {}).get("mcp", {})
                source = mcp.get("connector", {}).get("source", {}).get("connectorId")
                payload = mcp.get("openApiSchema", {}).get("inlinePayload")
                if source == KNOWLEDGE_SOURCE:
                    shapes: dict[str, Shape | None] = {"Retrieve": KNOWLEDGE}
                else:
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
            # OpenAPI targets return text only; anything else is unchecked (Task 10d).
            blocks.append({"type": "text", "text": NON_TEXT})
    out["content"] = blocks
    if "structuredContent" in out:
        structured = out["structuredContent"]
        trimmed = trim(structured, shape) if shape is not None else structured
        if len(json.dumps(trimmed).encode()) > MAX_RESULT_BYTES:
            del out["structuredContent"]  # the capped text block carries it
        else:
            out["structuredContent"] = trimmed
    return out


def knowledge_result(result: dict[str, Any]) -> dict[str, Any]:
    """A search's passages with their file names, and nothing else AWS put in them."""
    meta = {"_meta": result["_meta"]} if "_meta" in result else {}
    if result.get("isError"):
        return {"content": [{"type": "text", "text": SEARCH_FAILED}], "isError": True} | meta
    found: list[dict[str, Any]] = []
    for block in result.get("content") or []:
        for item in json.loads(block["text"])["retrievalResults"]:
            entry = {
                "document": item.get("location", {}).get("customDocumentLocation", {}).get("id"),
                "text": item.get("content", {}).get("text"),
                "score": round(float(item.get("score", 0)), 3),
            }
            page = item.get("metadata", {}).get("_excerpt_page_number")
            if page is not None:
                entry["page"] = int(page)
            found.append(entry)
    text = json.dumps({"results": found}, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": cap(text)}], "isError": False} | meta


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


# ---------------------------------------------------------------------- reconnect (Task 10c2)


class ReconnectFlags:
    """One-use reconnect requests, keyed `<member sub>#<catalog id>`, written by the
    backend with an `expires_at` epoch second (DynamoDB TTL removes stale ones later)."""

    def __init__(self, client: Any, table: str, clock: Callable[[], float] = time.time) -> None:
        self._client, self._table, self._clock = client, table, clock

    def take(self, sub: str, catalog: str) -> bool:
        """Consume the member's request for this catalog connector, if a live one exists.
        One delete both reads and removes it, so a retried call does not force twice."""
        old = self._client.delete_item(
            TableName=self._table,
            Key={"pk": {"S": f"{sub}#{catalog}"}},
            ReturnValues="ALL_OLD",
        ).get("Attributes")
        if not old:
            return False
        return int(old.get("expires_at", {}).get("N", "0")) > self._clock()


_flags: ReconnectFlags | None = None


def _reconnect_flags() -> ReconnectFlags | None:
    global _flags
    if _flags is None and RECONNECT_TABLE:
        import boto3  # type: ignore[import-not-found]  # in the Lambda runtime, not infra's venv

        _flags = ReconnectFlags(boto3.client("dynamodb"), RECONNECT_TABLE)
    return _flags


def bearer_subject(headers: Any) -> str | None:
    """The `sub` of the request's bearer token, read without checking the signature: the
    gateway's JWT authorizer has already verified it. The token is never logged."""
    if not isinstance(headers, dict):
        return None
    value = next((v for k, v in headers.items() if str(k).lower() == "authorization"), None)
    if not isinstance(value, str) or not value.lower().startswith("bearer "):
        return None
    parts = value[7:].strip().split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    sub = payload.get("sub") if isinstance(payload, dict) else None
    return sub if isinstance(sub, str) and sub else None


def catalog_of(tool: str) -> str:
    """`githubv2___getIssue` -> `github`."""
    return _VERSION_SUFFIX.sub("", tool.partition("___")[0])


def _forced(body: dict[str, Any], flags: ReconnectFlags | None, headers: Any) -> dict[str, Any]:
    """A tools/call from a member who asked to reconnect this connector gets
    `forceAuthentication`, so AgentCore drops the stored token and asks for consent."""
    if flags is None or body.get("method") != "tools/call":
        return body
    params = body.get("params")
    if not isinstance(params, dict):
        return body
    sub = bearer_subject(headers)
    tool = str(params.get("name", ""))
    if sub is None or "___" not in tool:
        return body
    catalog = catalog_of(tool)
    try:
        if not flags.take(sub, catalog):
            return body
    except Exception as exc:  # noqa: BLE001 (no reconnect is the safe outcome; never block the call)
        logger.error("reconnect lookup failed", extra={"error": type(exc).__name__})
        return body
    logger.info("reconnect forced", extra={"catalog": catalog})
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    forced = {CREDENTIAL_META: {"oauthCredentialProvider": {"forceAuthentication": True}}}
    return {**body, "params": {**params, "_meta": {**meta, **forced}}}


def on_request(mcp: dict[str, Any], flags: ReconnectFlags | None = None) -> dict[str, Any]:
    gateway_request = mcp["gatewayRequest"]
    body = gateway_request["body"]
    if isinstance(body, dict):
        body = _forced(body, flags, gateway_request.get("headers"))
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": body}}}


def _is_search(request: dict[str, Any], shapes: TargetShapes) -> bool:
    """Whether the call was a knowledge search; unknown counts as one."""
    tool = str((request.get("params") or {}).get("name", ""))
    target, _, operation = tool.partition("___")
    if operation != "Retrieve":
        return False
    try:
        by_operation = shapes.for_target(target)
    except Exception:  # noqa: BLE001 (hide the message rather than guess)
        return True
    return by_operation is None or by_operation.get(operation) == KNOWLEDGE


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
            shape = by_operation.get(operation)
            if shape == TOO_LARGE:
                raise LookupError("response schema too large to check")
            body = {
                **body,
                "result": knowledge_result(result)
                if shape == KNOWLEDGE
                else filter_result(result, shape),
            }
        except Exception as exc:  # noqa: BLE001 (fail closed on anything, without logging the result)
            logger.error("tool result withheld", extra={"tool": tool, "error": type(exc).__name__})
            body = {**body, "result": withheld(result)}
    elif is_call and isinstance(body, dict) and isinstance(body.get("error"), dict):
        # Gateway errors keep their code and data (a consent request is -32042); only an
        # oversized message is cut (Task 10d).
        message = body["error"].get("message")
        if _is_search(request, shapes) and body["error"].get("code") != POLICY_DENIED:
            body = {**body, "error": {"code": body["error"].get("code"), "message": SEARCH_FAILED}}
        elif isinstance(message, str):
            body = {**body, "error": {**body["error"], "message": cap(message)}}
    elif is_call and isinstance(body, str):
        body = cap(body)
    out["body"] = body
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": out}}


def lambda_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    mcp = event["mcp"]
    # REQUEST events carry `"gatewayResponse": null` (Task 10c F53; the guide says the field
    # is absent), so the value decides, not the key.
    if mcp.get("gatewayResponse") is not None:
        return on_response(mcp, _target_shapes())
    # Only the per-user gateway passes request headers (Task 10c2), so only its calls
    # can carry a member's reconnect request.
    headers = mcp.get("gatewayRequest", {}).get("headers")
    return on_request(mcp, _reconnect_flags() if headers else None)
