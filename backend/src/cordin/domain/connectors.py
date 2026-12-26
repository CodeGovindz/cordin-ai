"""Shared-credential connectors (Task 10, ADR-0004a, ADR-0005).

A connector is a workspace's own HTTP API, described by an OpenAPI 3 document and called
through the shared tool gateway with one credential (an API key, or none).

- Each schema edit creates an immutable **revision**, which becomes its own gateway
  target with a generated name. Agent versions pin the revision they were built with, so
  editing a connector never changes a published version (ADR-0005).
- The credential is kept outside Cordin's database: in Secrets Manager, read by the
  gateway through an AgentCore API key credential provider. Changing the key changes
  every revision at once; it is audited, not versioned.

Schemas are uploaded, never fetched from a URL, so the backend makes no request to an
address a user chose. The API's own server address is checked (`check_server_url`) so
the gateway is only ever pointed at public HTTPS hosts.
"""

import hashlib
import ipaddress
import json
import re
import secrets
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit

CONNECTOR_ID_PATTERN: Final = r"^con_[0-9a-f]{24}$"
OPERATION_ID_PATTERN: Final = r"^[A-Za-z][A-Za-z0-9]*(_[A-Za-z0-9]+)*$"
_OPERATION_ID_RE: Final = re.compile(OPERATION_ID_PATTERN)
MAX_OPERATION_ID: Final = 40  # `@tools/` + target (11) + `___` + 40 = 61 <= 64 (allowedTools)
MAX_OPERATIONS: Final = 20
MAX_SCHEMA_BYTES: Final = 100_000  # stored with the revision; DynamoDB items are 400 KB
MAX_CONNECTORS_PER_WORKSPACE: Final = 5  # each holds a secret: $0.40 a month (owner's choice)
GATEWAY_TOOL_NAME: Final = "tools"  # the harness tool entry for the shared gateway
_METHODS: Final = ("get", "put", "post", "delete", "patch")
_BLOCKED_SUFFIXES: Final = (
    ".local",
    ".localhost",
    ".internal",
    ".localdomain",
    ".amazonaws.com",
    ".aws",
    ".arpa",
)
_BLOCKED_HOSTS: Final = frozenset({"localhost", "metadata", "instance-data"})
_FORBIDDEN_HEADERS: Final = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "cookie", "x-amz-date"}
)
_PARAMETER_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Response media types the gateway accepts in an OpenAPI target. Anything else makes it
# fail the target after creation (Task 10c F52), so it is refused at upload instead.
GATEWAY_RESPONSE_MEDIA_TYPES: Final = (
    "application/json",
    "application/xml",
    "multipart/form-data",
    "application/x-www-form-urlencoded",
)

Resolver = Callable[[str], Iterable[str]]  # host -> IP addresses


def new_connector_id() -> str:
    return f"con_{secrets.token_hex(12)}"


def new_target_name() -> str:
    """Gateway target names: `r` + 10 hex. Never reused, so a deleted revision's tools
    can never come back under another revision (ADR-0005)."""
    return f"r{secrets.token_hex(5)}"


def tool_action(target_name: str, operation_id: str) -> str:
    """The gateway's tool name, which is also the Cedar action."""
    return f"{target_name}___{operation_id}"


def tool_selector(target_name: str, operation_id: str) -> str:
    """The exact `allowedTools` selector (ADR-0004 decision 3)."""
    return f"@{GATEWAY_TOOL_NAME}/{tool_action(target_name, operation_id)}"


class ConnectorValidationError(ValueError):
    """The schema or settings are unusable. The message is safe to show."""


class CredentialLocation(StrEnum):
    HEADER = "header"
    QUERY = "query"


@dataclass(frozen=True, slots=True)
class ApiKeyAuth:
    location: CredentialLocation
    parameter_name: str
    prefix: str | None = None  # e.g. "Bearer "

    def __post_init__(self) -> None:
        if not _PARAMETER_RE.fullmatch(self.parameter_name):
            raise ConnectorValidationError("parameter_name: letters, digits, '-' and '_' only")
        if (
            self.location is CredentialLocation.HEADER
            and self.parameter_name.lower() in _FORBIDDEN_HEADERS
        ):
            raise ConnectorValidationError(f"the {self.parameter_name} header cannot carry a key")
        if self.prefix is not None and not (0 < len(self.prefix) <= 64):
            raise ConnectorValidationError("prefix: 1 to 64 characters")


@dataclass(frozen=True, slots=True)
class Operation:
    operation_id: str
    method: str
    path: str
    summary: str
    # A 2xx JSON response schema is declared, so the tool filter keeps only its fields
    # (Task 10c). Without one, results are only capped at 20 KB.
    has_response_schema: bool = False


_RESPONSE_STATUSES: Final = ("200", "201", "2XX", "default")


def declares_response_schema(operation: dict[str, Any]) -> bool:
    """The same rule the tool-filter interceptor uses (infra/lambda/tool_filter)."""
    responses = operation.get("responses") or {}
    if not isinstance(responses, dict):
        return False
    for status in _RESPONSE_STATUSES:
        content = (responses.get(status) or {}).get("content") or {}
        for media, body in content.items():
            json_media = str(media).split(";")[0].strip().endswith("json")
            if json_media and isinstance(body, dict) and "schema" in body:
                return True
    return False


class ConnectorKind(StrEnum):
    OPENAPI = "openapi"  # an HTTP API described by an uploaded schema
    WEB = "web"  # pages from listed hosts, through Cordin's fetch Lambda (domain/web.py)
    KNOWLEDGE = "knowledge"  # search over uploaded documents (domain/knowledge.py)


@dataclass(frozen=True, slots=True)
class Connector:
    id: str
    tenant_id: str
    name: str
    description: str
    auth: ApiKeyAuth | None  # None: the API needs no credential
    current_revision: int
    created_by: str
    created_at: datetime
    updated_at: datetime
    credential_provider_arn: str | None = None
    secret_arn: str | None = None
    deleting: bool = False  # deletion started; repeating DELETE finishes it
    # Kill switch (Task 10c): a Cedar `forbid` on these operations of every revision, for
    # every agent version at once. `blocked_all` also covers operations of later revisions.
    blocked_all: bool = False
    blocked_operations: tuple[str, ...] = ()
    kind: ConnectorKind = ConnectorKind.OPENAPI
    # Knowledge connectors only, set once their knowledge base exists. Never shown.
    knowledge_base_id: str | None = None
    data_source_id: str | None = None

    @property
    def blocked(self) -> bool:
        return self.blocked_all or bool(self.blocked_operations)

    def blocks(self, operation_id: str) -> bool:
        return self.blocked_all or operation_id in self.blocked_operations


@dataclass(frozen=True, slots=True)
class Pin:
    """An agent version that pinned a revision of this connector."""

    agent_id: str
    version: int
    revision: int


class RevisionStatus(StrEnum):
    CREATING = "creating"
    READY = "ready"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ConnectorRevision:
    connector_id: str
    number: int
    target_name: str
    schema_sha256: str
    server_url: str
    operations: tuple[Operation, ...]
    status: RevisionStatus
    created_by: str
    created_at: datetime
    target_id: str | None = None
    web_hosts: tuple[str, ...] = ()  # web connectors only

    def operation(self, operation_id: str) -> Operation | None:
        return next((o for o in self.operations if o.operation_id == operation_id), None)


@dataclass(frozen=True, slots=True)
class ParsedSchema:
    canonical: str  # canonical JSON, what the gateway target receives
    sha256: str
    server_url: str
    operations: tuple[Operation, ...]
    web_hosts: tuple[str, ...] = ()


# ---------------------------------------------------------------------- server address


def _system_resolver(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectorValidationError(f"the server host {host} does not resolve") from exc
    return sorted({str(info[4][0]) for info in infos})


_HOST_LABEL: Final = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# RFC 3986 path characters (unreserved, sub-delims, ":", "@", "/" and percent escapes).
_PATH: Final = re.compile(r"^[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$")
# IPv6 ranges that carry an IPv4 address a translator may reach; `is_global` is true for
# NAT64's well-known prefix even when the embedded address is 169.254.169.254.
_TRANSLATED: Final = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("2001::/32"),  # Teredo
)


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _TRANSLATED):
            return False
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is not None:
            return _public(embedded)
    return ip.is_global and not ip.is_multicast


def public_host_problem(host: str) -> str | None:
    """Why `host` (lower case, no trailing dot) is not a public host name, or None. Static
    checks only, no DNS: connector URLs (below) and `web_fetch` hosts (Task 11b) share
    them."""
    if not host or "." not in host:
        return "the server URL needs a public host name"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "use a host name, not an IP address"
    labels = host.split(".")
    # A top-level label always starts with a letter, so `127.1`, `0177.0.0.1` and
    # `0x7f.1`, which some resolvers read as addresses, are refused here (Task 10d).
    if not all(_HOST_LABEL.fullmatch(label) for label in labels):
        return "the server host is not a valid host name"
    if not labels[-1][0].isalpha():
        return "use a host name, not an IP address"
    if (
        host in _BLOCKED_HOSTS
        or host.endswith(_BLOCKED_SUFFIXES)
        or f".{host}" in _BLOCKED_SUFFIXES
    ):
        return f"{host} is not a public API host"
    return None


def check_server_url(url: str, resolve: Resolver = _system_resolver) -> str:
    """The API's address, if the gateway may call it: HTTPS on port 443, a host name (not
    an IP), not a local, internal or AWS name, and resolving only to public addresses.

    DNS can change after this check. The gateway calls from AWS's network, not from a
    network of ours, so a later change can reach only public addresses or AWS's own; the
    name checks keep the obvious internal targets out.
    """
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ConnectorValidationError("the server URL must use https")
    if parts.username or parts.password:
        raise ConnectorValidationError("the server URL must not contain credentials")
    if parts.query or parts.fragment or "{" in url:
        raise ConnectorValidationError("the server URL must be a plain https://host/path")
    try:
        port = parts.port
    except ValueError as exc:
        raise ConnectorValidationError("the server URL has an invalid port") from exc
    if port not in (None, 443):
        raise ConnectorValidationError("the server URL must use port 443")
    host = (parts.hostname or "").rstrip(".").lower()
    problem = public_host_problem(host)
    if problem is not None:
        raise ConnectorValidationError(problem)
    if not _PATH.fullmatch(parts.path):
        raise ConnectorValidationError("the server URL path has characters a URL may not use")
    addresses = list(resolve(host))
    if not addresses:
        raise ConnectorValidationError(f"the server host {host} does not resolve")
    for address in addresses:
        if not _public(ipaddress.ip_address(address)):
            raise ConnectorValidationError(f"{host} resolves to a non-public address")
    path = parts.path.rstrip("/")
    return f"https://{host}{path}"


# ---------------------------------------------------------------------- OpenAPI


def schema_sha256(canonical: str) -> str:
    """Hash of the schema text a gateway target was given (drift check)."""
    return hashlib.sha256(canonical.encode()).hexdigest()


def _local_refs_only(node: Any) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#/"):
            raise ConnectorValidationError("only local $ref values (#/...) are allowed")
        for value in node.values():
            _local_refs_only(value)
    elif isinstance(node, list):
        for value in node:
            _local_refs_only(value)


def _check_response_media(document: dict[str, Any], op: dict[str, Any], where: str) -> None:
    """Refuse response media types the gateway does not support, naming the first one."""
    responses = op.get("responses")
    if not isinstance(responses, dict):
        return
    for status, response in responses.items():
        if isinstance(response, dict) and isinstance(response.get("$ref"), str):
            response = _local_ref(document, response["$ref"])
        content = response.get("content") if isinstance(response, dict) else None
        if not isinstance(content, dict):
            continue
        for media in content:
            base = str(media).split(";")[0].strip().lower()
            if base not in GATEWAY_RESPONSE_MEDIA_TYPES:
                raise ConnectorValidationError(
                    f"{where} response {status} uses {media}; the tool gateway supports "
                    f"only {', '.join(GATEWAY_RESPONSE_MEDIA_TYPES)}"
                )


def _local_ref(document: dict[str, Any], ref: str) -> Any:
    """Follow a local `#/a/b` reference; an unresolvable one yields None."""
    node: Any = document
    for part in ref.removeprefix("#/").split("/"):
        if not isinstance(node, dict):
            return None
        node = node.get(part.replace("~1", "/").replace("~0", "~"))
    return node


def parse_openapi(document: Any, resolve: Resolver = _system_resolver) -> ParsedSchema:
    """Validate an uploaded OpenAPI 3 document and list its operations."""
    if not isinstance(document, dict):
        raise ConnectorValidationError("the schema must be a JSON object")
    version = document.get("openapi")
    if not isinstance(version, str) or not version.startswith(("3.0.", "3.1.")):
        raise ConnectorValidationError("only OpenAPI 3.0 and 3.1 documents are supported")
    info = document.get("info")
    if not isinstance(info, dict) or not isinstance(info.get("title"), str):
        raise ConnectorValidationError("the schema needs info.title")
    servers = document.get("servers")
    if not isinstance(servers, list) or len(servers) != 1 or not isinstance(servers[0], dict):
        raise ConnectorValidationError("the schema needs exactly one entry in servers")
    if servers[0].get("variables"):
        raise ConnectorValidationError("server variables are not supported")
    server_url = check_server_url(str(servers[0].get("url", "")), resolve)
    _local_refs_only(document)
    paths = document.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise ConnectorValidationError("the schema has no paths")
    operations: list[Operation] = []
    for path, item in paths.items():
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(item, dict):
            raise ConnectorValidationError("paths must start with '/'")
        for method in _METHODS:
            op = item.get(method)
            if op is None:
                continue
            if not isinstance(op, dict):
                raise ConnectorValidationError(f"{method.upper()} {path} is not an object")
            op_id = op.get("operationId")
            if (
                not isinstance(op_id, str)
                or len(op_id) > MAX_OPERATION_ID
                or not _OPERATION_ID_RE.fullmatch(op_id)
            ):
                raise ConnectorValidationError(
                    f"{method.upper()} {path} needs an operationId of letters and digits, "
                    f"single underscores between them, at most {MAX_OPERATION_ID} characters"
                )
            _check_response_media(document, op, f"{method.upper()} {path}")
            summary = op.get("summary") or op.get("description") or ""
            operations.append(
                Operation(
                    op_id,
                    method.upper(),
                    path,
                    str(summary)[:200],
                    has_response_schema=declares_response_schema(op),
                )
            )
    if not operations:
        raise ConnectorValidationError("the schema has no operations")
    if len(operations) > MAX_OPERATIONS:
        raise ConnectorValidationError(f"at most {MAX_OPERATIONS} operations per connector")
    ids = [o.operation_id for o in operations]
    if len(set(ids)) != len(ids):
        raise ConnectorValidationError("operationId values must be unique")
    # The gateway calls the checked address, whatever the document said.
    servers_out = [{"url": server_url}]
    canonical_doc = {**document, "servers": servers_out}
    canonical = json.dumps(canonical_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if len(canonical.encode()) > MAX_SCHEMA_BYTES:
        raise ConnectorValidationError(f"the schema is larger than {MAX_SCHEMA_BYTES} bytes")
    return ParsedSchema(
        canonical=canonical,
        sha256=schema_sha256(canonical),
        server_url=server_url,
        operations=tuple(operations),
    )
