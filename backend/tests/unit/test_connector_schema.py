"""Connector schemas and server addresses (Task 10): only public HTTPS APIs, described
by small, self-contained OpenAPI 3 documents."""

import json
from collections.abc import Iterable
from typing import Any

import pytest

from cordin.domain.connectors import (
    MAX_OPERATIONS,
    ApiKeyAuth,
    ConnectorValidationError,
    CredentialLocation,
    check_server_url,
    new_target_name,
    parse_openapi,
    schema_sha256,
    tool_selector,
)
from tests.support.tools import PUBLIC_IP, openapi_doc, public_resolver


def resolves_to(*addresses: str) -> Any:
    def resolve(host: str) -> Iterable[str]:
        return list(addresses)

    return resolve


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com",
        "https://api.example.com/",
        "https://api.example.com/v1/",
        "https://API.Example.com.:443/v1",
        "https://api.example.com/v1/items~list/@me:read%20all",
    ],
)
def test_public_https_hosts_are_accepted(url: str) -> None:
    assert check_server_url(url, public_resolver).startswith("https://api.example.com")


def test_the_checked_address_is_normalised() -> None:
    assert check_server_url("https://API.Example.com.:443/v1/", public_resolver) == (
        "https://api.example.com/v1"
    )


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://api.example.com", "https"),
        ("https://user:pw@api.example.com", "credentials"),
        ("https://api.example.com:8443", "port 443"),
        ("https://api.example.com/?x=1", "plain"),
        ("https://api.example.com/#x", "plain"),
        ("https://{tenant}.example.com", "plain"),
        ("https://93.184.215.14", "host name"),
        ("https://[2606:2800:220:1::1]", "host name"),
        ("https://localhost", "public host name"),
        ("https://intranet", "public host name"),
        ("https://printer.local", "not a public"),
        ("https://db.internal", "not a public"),
        ("https://x.localhost", "not a public"),
        ("https://bucket.s3.amazonaws.com", "not a public"),
        ("https://foo.on.aws", "not a public"),
        ("https://amazonaws.com", "not a public"),
        ("https://1.0.0.127.in-addr.arpa", "not a public"),
        ("https://api.example.com:abc", "invalid port"),
        # Numeric forms some resolvers read as addresses (Task 10d).
        ("https://127.1", "host name"),
        ("https://0177.0.0.1", "host name"),
        ("https://0x7f.1", "host name"),
        ("https://api.example.123", "host name"),
        ("https://my_api.example.com", "valid host name"),
        ("https://api..example.com", "valid host name"),
        ("https://-api.example.com", "valid host name"),
        ("https://api.example.com/a b", "path"),
        ("https://api.example.com/a\\b", "path"),
        ('https://api.example.com/a"b', "path"),
    ],
)
def test_unsafe_server_urls_are_refused(url: str, reason: str) -> None:
    with pytest.raises(ConnectorValidationError, match=reason):
        check_server_url(url, public_resolver)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",  # instance metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",  # noqa: S104 (an address to refuse, not to bind)
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
        # IPv6 forms that carry an IPv4 address (Task 10d).
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254, which `is_global` accepts
        "64:ff9b:1::a00:1",
        "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
    ],
)
def test_names_that_resolve_to_private_addresses_are_refused(address: str) -> None:
    with pytest.raises(ConnectorValidationError, match="non-public"):
        check_server_url("https://api.example.com", resolves_to(address))


def test_one_private_address_among_public_ones_is_enough_to_refuse() -> None:
    with pytest.raises(ConnectorValidationError, match="non-public"):
        check_server_url("https://api.example.com", resolves_to(PUBLIC_IP, "10.1.2.3"))


def test_a_name_that_does_not_resolve_is_refused() -> None:
    with pytest.raises(ConnectorValidationError, match="does not resolve"):
        check_server_url("https://api.example.com", resolves_to())


# ---------------------------------------------------------------------- documents


def test_a_valid_document_lists_its_operations() -> None:
    parsed = parse_openapi(openapi_doc(["getAnything", "list_items"]), public_resolver)

    assert [o.operation_id for o in parsed.operations] == ["getAnything", "list_items"]
    assert parsed.operations[0].method == "GET"
    assert parsed.server_url == "https://api.example.com/v1"
    assert parsed.sha256 == schema_sha256(parsed.canonical)


def test_the_gateway_gets_the_checked_server_address() -> None:
    doc = openapi_doc(server="https://API.example.com:443/v1/")
    canonical = json.loads(parse_openapi(doc, public_resolver).canonical)
    assert canonical["servers"] == [{"url": "https://api.example.com/v1"}]


def test_equal_documents_hash_the_same_whatever_the_key_order() -> None:
    doc = openapi_doc()
    reordered = dict(reversed(list(doc.items())))
    assert (
        parse_openapi(doc, public_resolver).sha256
        == parse_openapi(reordered, public_resolver).sha256
    )


def _with(**changes: Any) -> dict[str, Any]:
    return {**openapi_doc(), **changes}


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ([], "JSON object"),
        (_with(openapi="2.0"), "OpenAPI 3"),
        (_with(openapi="3.2.0"), "OpenAPI 3"),
        (_with(info={}), "info.title"),
        (_with(servers=[]), "exactly one"),
        (
            _with(servers=[{"url": "https://a.example.com"}, {"url": "https://b.example.com"}]),
            "exactly one",
        ),
        (
            _with(servers=[{"url": "https://api.example.com", "variables": {"v": {}}}]),
            "variables",
        ),
        (_with(paths={}), "no paths"),
        (_with(paths={"/x": {"parameters": []}}), "no operations"),
        (_with(paths={"x": {"get": {"operationId": "a"}}}), "start with"),
        (_with(paths={"/x": {"get": {"summary": "no id"}}}), "operationId"),
        (_with(paths={"/x": {"get": {"operationId": "has-dash"}}}), "operationId"),
        (_with(paths={"/x": {"get": {"operationId": "two__underscores"}}}), "operationId"),
        (_with(paths={"/x": {"get": {"operationId": "a" * 41}}}), "operationId"),
        (
            _with(paths={"/x": {"get": {"operationId": "a"}}, "/y": {"get": {"operationId": "a"}}}),
            "unique",
        ),
        (
            _with(
                paths={
                    "/x": {
                        "get": {
                            "operationId": "a",
                            "parameters": [{"$ref": "https://evil.example.com/p.json"}],
                        }
                    }
                }
            ),
            "local",
        ),
        (_with(servers=[{"url": "http://api.example.com"}]), "https"),
    ],
)
def test_invalid_documents_are_refused(document: Any, reason: str) -> None:
    with pytest.raises(ConnectorValidationError, match=reason):
        parse_openapi(document, public_resolver)


def test_at_most_twenty_operations() -> None:
    parse_openapi(openapi_doc([f"op{i}" for i in range(MAX_OPERATIONS)]), public_resolver)
    with pytest.raises(ConnectorValidationError, match="at most"):
        parse_openapi(openapi_doc([f"op{i}" for i in range(MAX_OPERATIONS + 1)]), public_resolver)


def test_large_documents_are_refused() -> None:
    doc = openapi_doc()
    doc["info"]["description"] = "x" * 100_001
    with pytest.raises(ConnectorValidationError, match="larger"):
        parse_openapi(doc, public_resolver)


# ---------------------------------------------------------------------- names and auth


def test_selectors_fit_the_allowed_tools_limit() -> None:
    selector = tool_selector(new_target_name(), "a" * 40)
    assert len(selector) <= 64
    assert selector.startswith("@tools/r")


def test_target_names_are_never_reused() -> None:
    assert len({new_target_name() for _ in range(1000)}) == 1000


@pytest.mark.parametrize("header", ["Host", "cookie", "Content-Length", "X-Amz-Date"])
def test_keys_cannot_go_in_reserved_headers(header: str) -> None:
    with pytest.raises(ConnectorValidationError):
        ApiKeyAuth(CredentialLocation.HEADER, header)


def test_query_parameters_may_use_any_safe_name() -> None:
    assert ApiKeyAuth(CredentialLocation.QUERY, "host").parameter_name == "host"
    with pytest.raises(ConnectorValidationError):
        ApiKeyAuth(CredentialLocation.QUERY, "api key")


# Task 10c F52: the gateway fails a target whose responses use any other media type, so
# such documents are refused at upload, before anything is created in AWS.
def _with_response(response: dict[str, Any], **components: Any) -> dict[str, Any]:
    doc = openapi_doc()
    doc["paths"]["/op0"]["get"]["responses"] = {"200": response}
    if components:
        doc["components"] = components
    return doc


@pytest.mark.parametrize(
    "media",
    [
        "application/json",
        "application/json; charset=utf-8",
        "Application/XML",
        "multipart/form-data",
        "application/x-www-form-urlencoded",
    ],
)
def test_supported_response_media_types_are_accepted(media: str) -> None:
    doc = _with_response({"description": "ok", "content": {media: {}}})
    assert parse_openapi(doc, public_resolver).operations


@pytest.mark.parametrize(
    "media",
    ["text/plain", "application/octet-stream", "text/html", "*/*", "application/problem+json"],
)
def test_unsupported_response_media_types_are_refused(media: str) -> None:
    doc = _with_response({"description": "ok", "content": {"application/json": {}, media: {}}})
    with pytest.raises(ConnectorValidationError) as err:
        parse_openapi(doc, public_resolver)
    message = str(err.value)
    assert f"GET /op0 response 200 uses {media}" in message
    assert "application/json" in message


def test_media_types_of_referenced_responses_are_checked() -> None:
    doc = _with_response(
        {"$ref": "#/components/responses/Text"},
        responses={"Text": {"description": "ok", "content": {"text/plain": {}}}},
    )
    with pytest.raises(ConnectorValidationError, match="uses text/plain"):
        parse_openapi(doc, public_resolver)


def test_responses_without_content_are_accepted() -> None:
    assert parse_openapi(_with_response({"description": "no body"}), public_resolver).operations
