"""The web connectors' fetch Lambda (Task 11b): which URLs, addresses and redirects it
follows, and what it returns. No network."""

import importlib.util
import io
import logging
import socket
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

HANDLER = Path(__file__).resolve().parents[1] / "lambda" / "web_fetch" / "handler.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("web_fetch_handler", HANDLER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["web_fetch_handler"] = module
    spec.loader.exec_module(module)
    return module


handler = _load()
HOSTS = frozenset({"docs.example.com", "httpbin.org"})
PUBLIC = "93.184.215.14"
TARGET = "r0123456789"


class Page:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"hello",
        content_type: str = "text/plain",
        location: str | None = None,
        encoding: str | None = None,
    ) -> None:
        self.status = status
        self._body = io.BytesIO(body)
        self._headers = {
            "Content-Type": content_type,
            "Location": location,
            "Content-Encoding": encoding,
        }

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read1(self, size: int) -> bytes:
        return self._body.read(size)


class Web:
    """Pages by (host, path), and addresses by host."""

    def __init__(self, pages: dict[tuple[str, str], Page], addresses: list[str] | None = None):
        self.pages = pages
        self.addresses = [PUBLIC] if addresses is None else addresses
        self.opened: list[tuple[str, str, str]] = []

    def resolve(self, host: str) -> list[str]:
        return self.addresses

    def open(self, host: str, address: str, path: str, timeout: float) -> Page:
        self.opened.append((host, address, path))
        return self.pages[(host, path)]

    def fetch(self, url: str, **kw: Any) -> dict[str, Any]:
        found: dict[str, Any] = handler.fetch(
            url, HOSTS, resolver=self.resolve, opener=self.open, **kw
        )
        return found


def one(page: Page, path: str = "/") -> Web:
    return Web({("httpbin.org", path): page})


# ----------------------------------------------------------------- URLs


def test_a_listed_page_is_read_from_the_checked_address() -> None:
    web = one(Page(body=b"hi"), "/a?b=1")
    got = web.fetch("https://HTTPBIN.org.:443/a?b=1#c")
    assert got == {
        "url": "https://HTTPBIN.org.:443/a?b=1#c",
        "status": 200,
        "text": "hi",
        "truncated": False,
    }
    assert web.opened == [("httpbin.org", PUBLIC, "/a?b=1")]


@pytest.mark.parametrize(
    "url",
    [
        "http://httpbin.org/",
        "https://evil.example.org/",
        "https://example.com/",
        "https://api.docs.example.com/",
        "https://httpbin.org@evil.org/",
        "https://evil.org#@httpbin.org",
        "https://httpbin.org:8443/",
        "https://127.0.0.1:8080/ping",
        "https://[::1]/",
        "https://httpbin.org /",
        "https://httpbin.org\t.evil.org/",
        "https://httpb\u0131n.org/",
        "file:///etc/passwd",
        "",
        "https://" + "a" * 2050 + ".org",
    ],
)
def test_other_urls_are_refused_without_a_request(url: str) -> None:
    web = Web({})
    with pytest.raises(handler.Refused, match="only https"):
        web.fetch(url)
    assert web.opened == []


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.1"],
        ["169.254.169.254"],
        ["::1"],
        ["fd00:ec2::254"],
        ["64:ff9b::a9fe:a9fe"],
        ["::ffff:127.0.0.1"],
        [PUBLIC, "10.0.0.1"],
        [],
    ],
)
def test_a_name_with_any_non_public_address_is_refused(addresses: list[str]) -> None:
    web = Web({}, addresses)
    with pytest.raises(handler.Refused, match="public address"):
        web.fetch("https://httpbin.org/")
    assert web.opened == []


# ----------------------------------------------------------------- redirects (F76)


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1:8080/ping",
        "https://127.0.0.1:8080/ping",
        "http://169.254.169.254/latest/meta-data/",
        "https://example.com/",
        "//evil.org/x",
        "http://httpbin.org/plain",
    ],
)
def test_a_redirect_off_the_rules_is_refused_before_it_is_followed(location: str) -> None:
    web = one(Page(status=302, location=location))
    with pytest.raises(handler.Refused, match="only https"):
        web.fetch("https://httpbin.org/")
    assert web.opened == [("httpbin.org", PUBLIC, "/")]


def test_an_allowed_redirect_is_followed_and_checked_again() -> None:
    web = Web(
        {
            ("httpbin.org", "/"): Page(status=301, location="https://docs.example.com/x"),
            ("docs.example.com", "/x"): Page(status=302, location="y?q=1"),
            ("docs.example.com", "/y?q=1"): Page(body=b"there"),
        }
    )
    got = web.fetch("https://httpbin.org/")
    assert got["text"] == "there"
    assert got["url"] == "https://docs.example.com/y?q=1"


def test_a_redirect_to_a_listed_name_that_resolves_privately_is_refused() -> None:
    web = one(Page(status=302, location="https://docs.example.com/"))
    web.resolve = lambda host: ["127.0.0.1"] if host == "docs.example.com" else [PUBLIC]  # type: ignore[method-assign]
    with pytest.raises(handler.Refused, match="public address"):
        web.fetch("https://httpbin.org/")


def test_redirects_stop_after_three() -> None:
    web = one(Page(status=302, location="/"))
    with pytest.raises(handler.Refused, match="too many redirects"):
        web.fetch("https://httpbin.org/")
    assert len(web.opened) == 4


# ----------------------------------------------------------------- content


def test_html_becomes_its_visible_text() -> None:
    page = (
        b"<html><head><title>Docs</title><style>x{}</style></head><body>"
        b"<script>steal()</script><h1>Install</h1><p>Run   <b>pip</b> &amp; go.</p>"
        b"<noscript>no</noscript></body></html>"
    )
    got = one(Page(body=page, content_type="text/html; charset=utf-8")).fetch(
        "https://httpbin.org/"
    )
    assert got["text"] == "Docs\nInstall\nRun pip & go."


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "application/problem+json", "text/markdown", "application/rss+xml"],
)
def test_text_formats_are_read(content_type: str) -> None:
    got = one(Page(body=b"{}", content_type=content_type)).fetch("https://httpbin.org/")
    assert got["text"] == "{}"


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (Page(content_type="image/png"), "only text pages"),
        (Page(content_type=""), "only text pages"),
        (Page(encoding="gzip"), "compressed"),
    ],
)
def test_other_responses_are_refused(page: Page, reason: str) -> None:
    with pytest.raises(handler.Refused, match=reason):
        one(page).fetch("https://httpbin.org/")


def test_long_pages_are_cut_and_say_so() -> None:
    got = one(Page(body="é".encode() * 2_000_000)).fetch("https://httpbin.org/")
    assert got["truncated"] is True
    assert len(got["text"].encode()) <= handler.MAX_TEXT_BYTES


def test_an_error_page_is_returned_with_its_status() -> None:
    got = one(Page(status=404, body=b"missing")).fetch("https://httpbin.org/")
    assert (got["status"], got["text"]) == (404, "missing")


def test_a_slow_page_is_given_up() -> None:
    ticks = iter([0.0, 1.0, 100.0, 101.0, 102.0])
    with pytest.raises(handler.Refused, match="too long"):
        one(Page()).fetch("https://httpbin.org/", clock=lambda: next(ticks))


def test_the_connection_goes_to_the_checked_address_with_the_hosts_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialled: list[tuple[str, int]] = []
    names: list[str] = []

    class Tls:
        check_hostname = True
        verify_mode = 2

        def wrap_socket(self, sock: Any, server_hostname: str) -> Any:
            names.append(server_hostname)
            return sock

    def create_connection(address: tuple[str, int], timeout: float) -> object:
        dialled.append(address)
        return object()

    monkeypatch.setattr(socket, "create_connection", create_connection)
    connection = handler.PinnedConnection("httpbin.org", PUBLIC, Tls(), 1.0)
    connection.connect()
    assert dialled == [(PUBLIC, 443)]
    assert names == ["httpbin.org"]


# ----------------------------------------------------------------- the tool call


class FakeDynamo:
    def __init__(self, items: dict[str, list[str]]) -> None:
        self.items = items
        self.reads: list[str] = []

    def get_item(self, **kw: Any) -> dict[str, Any]:
        key = kw["Key"]["pk"]["S"]
        self.reads.append(key)
        if key not in self.items:
            return {}
        return {"Item": {"hosts": {"L": [{"S": h} for h in self.items[key]]}}}


def context(tool: str = f"{TARGET}___fetch") -> Any:
    custom = {"bedrockAgentCoreToolName": tool}
    return SimpleNamespace(client_context=SimpleNamespace(custom=custom))


def table(items: dict[str, list[str]] | None = None) -> Any:
    return handler.HostsTable(
        FakeDynamo({TARGET: ["httpbin.org"]} if items is None else items), "t"
    )


@pytest.mark.parametrize(
    "tool",
    ["r0123456789___other", "r0123456789", "other___fetch", "R0123456789___fetch", ""],
)
def test_only_fetch_on_a_web_target_is_answered(tool: str) -> None:
    got = handler.answer({"url": "https://httpbin.org/"}, context(tool), table())
    assert got == {"error": "this web tool is not set up"}


def test_a_direct_invocation_without_gateway_context_is_refused() -> None:
    got = handler.answer({"url": "https://httpbin.org/"}, SimpleNamespace(), table())
    assert got == {"error": "this web tool is not set up"}


def test_a_target_without_stored_hosts_is_refused() -> None:
    got = handler.answer({"url": "https://httpbin.org/"}, context(), table({}))
    assert got == {"error": "this web tool is not set up"}


@pytest.mark.parametrize("event", [{}, {"url": 3}, None])
def test_a_missing_url_is_refused(event: Any) -> None:
    assert handler.answer(event, context(), table()) == {"error": "give the page as a url"}


def test_refusals_name_the_allowed_hosts() -> None:
    got = handler.answer({"url": "https://evil.org/"}, context(), table())
    assert got["error"].endswith("httpbin.org")


def test_network_failures_are_reported_without_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise OSError("secret-internal-detail")

    monkeypatch.setattr(handler, "fetch", boom)
    got = handler.answer({"url": "https://httpbin.org/"}, context(), table())
    assert got == {"error": "could not read the page (OSError)"}


def test_hosts_are_read_once_per_target_and_missing_ones_again() -> None:
    fake = FakeDynamo({TARGET: ["httpbin.org"]})
    hosts = handler.HostsTable(fake, "t")
    for _ in range(3):
        hosts.get(TARGET)
        hosts.get("r9999999999")
    assert fake.reads.count(TARGET) == 1
    assert fake.reads.count("r9999999999") == 3


def test_urls_paths_and_pages_are_never_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = one(Page(body=b"the-page-text"), "/path-secret?q=query-secret")
    real = handler.fetch
    monkeypatch.setattr(
        handler,
        "fetch",
        lambda url, hosts: real(url, hosts, resolver=web.resolve, opener=web.open),
    )
    monkeypatch.setattr(handler, "_table", table())
    with caplog.at_level(logging.INFO):
        handler.lambda_handler({"url": "https://httpbin.org/path-secret?q=query-secret"}, context())
        handler.lambda_handler({"url": "https://evil.org/query-secret"}, context())
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "path-secret" not in text
    assert "query-secret" not in text
    assert "the-page-text" not in text
    assert "httpbin.org" in text
