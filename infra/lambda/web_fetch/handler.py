"""The `fetch` tool of Cordin's web connectors (Task 11b, ADR-0012).

A gateway Lambda target is told the target and tool it was called as, never the caller,
so each web connector revision is its own target and its hosts are read from HOSTS_TABLE
by target name. Cedar on the gateway decides which agent may call which target.

Every URL, including every redirect target, must be `https` on port 443 to a listed host
whose addresses are all public; the connection goes to the address that was checked, so a
later DNS answer cannot redirect it. No cookies, credentials or trace headers are sent.
The function has no network of its own to reach and may only read the table and write its
logs; it runs outside the agent's runtime VM, unlike the harness's own `web_fetch`
(Task 11 F76). Paths, queries and page contents are never logged.
"""

import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

logger = logging.getLogger()
logger.setLevel(logging.INFO)

HOSTS_TABLE: Final = os.environ.get("HOSTS_TABLE", "")
MAX_REDIRECTS: Final = 3
MAX_BYTES: Final = 1_000_000  # read from the site
MAX_TEXT_BYTES: Final = 15_000  # returned; the tool filter caps results at 20 KB
TOTAL_SECONDS: Final = 15.0
STEP_SECONDS: Final = 5.0  # connect, and each read
USER_AGENT: Final = "CordinWebFetch/1.0"

_PLAIN_URL: Final = re.compile(r"^[!-~]{1,2048}$")
_TARGET: Final = re.compile(r"^r[0-9a-f]{10}$")
_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})
_TEXT_TYPES: Final = frozenset({"application/json", "application/xml", "application/xhtml+xml"})
# IPv6 ranges that carry an IPv4 address (the connector check's rule, Task 10d).
_TRANSLATED: Final = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("2001::/32"),
)

Resolver = Callable[[str], list[str]]
Opener = Callable[[str, str, str, float], Any]  # host, address, path, timeout -> response


class Refused(Exception):  # noqa: N818 (an answer to the caller, not a fault)
    """The URL or the response is not allowed. The message goes to the model."""


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _TRANSLATED):
            return False
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is not None:
            return _public(str(embedded))
    return ip.is_global and not ip.is_multicast


def check_url(url: str, hosts: frozenset[str]) -> tuple[str, str]:
    """(host, path with query) of an allowed URL, or Refused."""
    allowed = "only https:// pages on these hosts may be read: " + ", ".join(sorted(hosts))
    if not _PLAIN_URL.fullmatch(url):
        raise Refused(allowed)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused(allowed) from None
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443):
        raise Refused(allowed)
    if host not in hosts:
        raise Refused(allowed)
    path = parts.path or "/"
    return host, f"{path}?{parts.query}" if parts.query else path


def resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    # IPv4 first: the function has no IPv6 route.
    return [str(i[4][0]) for i in sorted(infos, key=lambda i: i[0] != socket.AF_INET)]


class PinnedConnection(http.client.HTTPSConnection):
    """HTTPS to a given address, with the host's name for TLS and the `Host` header."""

    def __init__(self, host: str, address: str, tls: ssl.SSLContext, timeout: float) -> None:
        super().__init__(host, 443, timeout=timeout, context=tls)
        self._address, self._tls = address, tls

    def connect(self) -> None:
        sock = socket.create_connection((self._address, 443), self.timeout)
        self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)


def open_page(host: str, address: str, path: str, timeout: float) -> Any:
    connection = PinnedConnection(host, address, ssl.create_default_context(), timeout)
    connection.request(
        "GET",
        path,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,text/plain,application/json,application/xml;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
    )
    return connection.getresponse()


class _Text(HTMLParser):
    """Visible text of a page: no scripts or styles, one line per block."""

    _SKIP: Final = frozenset({"script", "style", "noscript", "template", "svg"})
    _BLOCK: Final = frozenset(
        {
            "p",
            "div",
            "br",
            "li",
            "tr",
            "table",
            "section",
            "article",
            "header",
            "footer",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "title",
            "pre",
            "ul",
            "ol",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._hidden += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._hidden = max(self._hidden - 1, 0)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def html_text(page: str) -> str:
    parser = _Text()
    parser.feed(page)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)


def _media(response: Any) -> tuple[str, str]:
    value = str(response.getheader("Content-Type") or "").strip()
    media, _, params = value.partition(";")
    charset = "utf-8"
    for param in params.split(";"):
        key, _, chosen = param.strip().partition("=")
        if key.lower() == "charset" and chosen:
            charset = chosen.strip('"')
    return media.strip().lower(), charset


def _read(response: Any, deadline: float, clock: Callable[[], float]) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size <= MAX_BYTES:
        if clock() > deadline:
            raise Refused("the page took too long to read")
        chunk = response.read1(65_536)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def fetch(
    url: str,
    hosts: frozenset[str],
    *,
    resolver: Resolver = resolve,
    opener: Opener = open_page,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    deadline = clock() + TOTAL_SECONDS
    for _ in range(MAX_REDIRECTS + 1):
        host, path = check_url(url, hosts)
        addresses = resolver(host)
        if not addresses or not all(_public(a) for a in addresses):
            raise Refused(f"{host} does not resolve to a public address")
        if clock() > deadline:
            raise Refused("the page took too long to read")
        response = opener(host, addresses[0], path, STEP_SECONDS)
        location = response.getheader("Location")
        if response.status in _REDIRECTS and location:
            url = urljoin(url, location.strip())
            continue
        media, charset = _media(response)
        if not (
            media.startswith("text/") or media in _TEXT_TYPES or media.endswith(("+json", "+xml"))
        ):
            raise Refused(f"only text pages can be read, not {media[:80] or 'an unknown type'}")
        if str(response.getheader("Content-Encoding") or "identity").lower() != "identity":
            raise Refused("the site sent a compressed page")
        raw = _read(response, deadline, clock)
        try:
            text = raw[:MAX_BYTES].decode(charset, errors="replace")
        except LookupError:
            text = raw[:MAX_BYTES].decode("utf-8", errors="replace")
        if media in ("text/html", "application/xhtml+xml"):
            text = html_text(text)
        encoded = text.encode()
        truncated = len(raw) > MAX_BYTES or len(encoded) > MAX_TEXT_BYTES
        if len(encoded) > MAX_TEXT_BYTES:
            text = encoded[:MAX_TEXT_BYTES].decode(errors="ignore")
        logger.info("fetched %s %s %s bytes", host, response.status, len(raw))
        return {"url": url, "status": response.status, "text": text, "truncated": truncated}
    raise Refused("too many redirects")


# ---------------------------------------------------------------------- hosts


class HostsTable:
    def __init__(self, client: Any, table: str) -> None:
        self._client, self._table = client, table
        self._cache: dict[str, frozenset[str]] = {}  # a target's hosts never change

    def get(self, target: str) -> frozenset[str] | None:
        if target not in self._cache:
            item = self._client.get_item(
                TableName=self._table, Key={"pk": {"S": target}}, ConsistentRead=True
            ).get("Item")
            if not item or "hosts" not in item:
                return None
            self._cache[target] = frozenset(h["S"] for h in item["hosts"]["L"])
        return self._cache[target]


def _make_table() -> HostsTable | None:
    """At load time, in Lambda's init phase (Task 11 F75)."""
    if not HOSTS_TABLE:
        return None
    try:
        import boto3  # type: ignore[import-not-found]  # in the Lambda runtime, not infra's venv
    except ImportError:  # tests, where boto3 is absent
        return None
    return HostsTable(boto3.client("dynamodb"), HOSTS_TABLE)


_table: HostsTable | None = _make_table()


def called_target(context: Any) -> str | None:
    """The target name of a `fetch` call from the gateway, e.g. `r0123456789___fetch`."""
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    target, sep, tool = str(custom.get("bedrockAgentCoreToolName", "")).partition("___")
    return target if sep and tool == "fetch" and _TARGET.fullmatch(target) else None


def answer(event: Any, context: Any, table: HostsTable | None) -> dict[str, Any]:
    target = called_target(context)
    hosts = table.get(target) if table is not None and target is not None else None
    if not hosts:
        return {"error": "this web tool is not set up"}
    url = event.get("url") if isinstance(event, dict) else None
    if not isinstance(url, str):
        return {"error": "give the page as a url"}
    try:
        return fetch(url, hosts)
    except Refused as exc:
        return {"error": str(exc)}
    except (OSError, http.client.HTTPException, ValueError) as exc:
        logger.warning("fetch failed %s", type(exc).__name__)
        return {"error": f"could not read the page ({type(exc).__name__})"}


def lambda_handler(event: Any, context: Any) -> dict[str, Any]:
    result = answer(event, context, _table)
    if "error" in result:
        logger.info("fetch refused %s", json.dumps(result["error"].split(":")[0][:80]))
    return result
