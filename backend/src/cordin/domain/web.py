"""Web fetch connectors (Task 11b, ADR-0012): read pages from hosts an owner lists.

A web connector is a workspace connector whose revision is a gateway target backed by
Cordin's fetch Lambda instead of an OpenAPI schema. It has one operation, `fetch`, and its
hosts are fixed per revision, so versions pin them like a schema (ADR-0005).

The revision's definition is canonical JSON of the hosts and the tool as the gateway gets
it. Its hash is what a version pins and the drift check compares.

The harness's own `web_fetch` is not offered: it runs in the runtime VM and follows
redirects there, including to the VM's loopback services (Task 11 F76).
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Final

from cordin.domain.connectors import (
    ConnectorValidationError,
    Operation,
    ParsedSchema,
    public_host_problem,
)

WEB_OPERATION: Final = "fetch"
MAX_WEB_HOSTS: Final = 10


def check_web_hosts(hosts: Sequence[str]) -> tuple[str, ...]:
    """Lower-case public host names, sorted. Exact names: subdomains are not included."""
    if not 1 <= len(hosts) <= MAX_WEB_HOSTS:
        raise ConnectorValidationError(f"list 1 to {MAX_WEB_HOSTS} hosts")
    found = []
    for raw in hosts:
        host = raw.strip().rstrip(".").lower()
        problem = public_host_problem(host)
        if problem is not None:
            raise ConnectorValidationError(f"{raw.strip()[:80]!r}: {problem}")
        found.append(host)
    if len(set(found)) != len(found):
        raise ConnectorValidationError("list each host once")
    return tuple(sorted(found))


def web_tool(hosts: Sequence[str]) -> dict[str, Any]:
    """The tool definition the gateway target gets. The description names the hosts, so
    the model knows where it may look."""
    return {
        "name": WEB_OPERATION,
        "description": (
            "Read a web page over https and get its text. Only these hosts are allowed: "
            + ", ".join(hosts)
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "An https:// URL on an allowed host"}
            },
            "required": ["url"],
        },
    }


def web_definition(hosts: Sequence[str], tool: dict[str, Any]) -> str:
    return json.dumps({"hosts": sorted(hosts), "tool": tool}, sort_keys=True, separators=(",", ":"))


def parse_web(hosts: Sequence[str]) -> ParsedSchema:
    """The same shape `parse_openapi` returns, so connectors treat both kinds alike."""
    checked = check_web_hosts(hosts)
    canonical = web_definition(checked, web_tool(checked))
    return ParsedSchema(
        canonical=canonical,
        sha256=hashlib.sha256(canonical.encode()).hexdigest(),
        server_url="",
        operations=(Operation(WEB_OPERATION, "get", "/", "Read a web page"),),
        web_hosts=checked,
    )
