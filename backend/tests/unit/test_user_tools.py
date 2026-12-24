"""Per-user tools offline (Task 10b): the GitHub catalog entry, the compiled harness
entry and role grants, consent links, and the builder."""

import dataclasses
import json
from typing import Any

import pytest

from cordin.domain.catalog import CATALOG, GITHUB, catalog_for_target
from cordin.domain.compiler import (
    ACCESS_TOKEN_TYPE,
    create_request,
    role_policy,
    tool_selectors,
)
from cordin.domain.connectors import parse_openapi
from cordin.domain.lifecycle import DeploymentState, PinnedTool
from cordin.integrations.agentcore_builder import AgentCoreBuilder, BuildError
from cordin.integrations.agentcore_user_tools import AgentCoreUserTools, UserToolsConfig
from cordin.runners.events import ConsentRequired, ToolResult
from cordin.runners.harness_mapping import consent_url, map_harness_stream
from tests.support.tools import PORTAL_URL, USER_GATEWAY, public_resolver
from tests.unit.test_agentcore_builder import (
    CONFIG,
    FakeBedrock,
    FakeIam,
    FakeLogs,
    deployment,
    noop,
    version,
)
from tests.unit.test_agentcore_tools import ToolControl
from tests.unit.test_compiler import CTX, spec

GITHUB_PIN = PinnedTool(
    gateway="user",
    connector_id="github",
    revision=2,
    target_name="githubv2",
    target_id="U000000001",
    schema_sha256=GITHUB.schema_sha256,
    operations=["getAuthenticatedUser", "listMyRepositories"],
)
SHARED_PIN = PinnedTool(
    connector_id="con_" + "1" * 24,
    revision=1,
    target_name="r0123456789",
    target_id="T000000001",
    schema_sha256="0" * 64,
    operations=["getItem"],
)


# ----------------------------------------------------------------- catalog


def test_the_github_schema_passes_the_connector_rules() -> None:
    parsed = parse_openapi(dict(GITHUB.document), public_resolver)
    assert parsed.server_url == "https://api.github.com"
    assert [(o.operation_id, o.method, o.path) for o in parsed.operations] == [
        (o.operation_id, o.method, o.path) for o in GITHUB.operations
    ]
    assert all(o.has_response_schema for o in parsed.operations)  # results are trimmed
    assert all(o.has_response_schema for o in GITHUB.operations)


def test_github_is_read_only_with_the_least_scope() -> None:
    assert GITHUB.scopes == ("read:user",)
    assert all(o.method == "GET" for o in GITHUB.operations)


def test_catalog_selectors_fit_the_limit() -> None:
    for connector in CATALOG.values():
        for op in connector.operations:
            assert len(f"@user/{connector.target_name}___{op.operation_id}") <= 64
    assert catalog_for_target("githubv2") is GITHUB
    assert catalog_for_target("githubv1") is None  # retired: no declared response fields


def test_the_schema_hash_is_stable() -> None:
    assert GITHUB.schema_sha256 == GITHUB.schema_sha256
    assert json.loads(GITHUB.canonical_schema)["servers"] == [{"url": "https://api.github.com"}]


# ----------------------------------------------------------------- compiler


WITH_BOTH = dataclasses.replace(
    CTX,
    gateway_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/cordin-dev-tools-abcdefghij",
    user_gateway=USER_GATEWAY,
)


def test_catalog_tools_use_token_exchange_on_the_user_gateway() -> None:
    request = create_request(spec(), WITH_BOTH, [GITHUB_PIN])

    [entry] = request["tools"]
    assert entry["name"] == "user"
    gateway = entry["config"]["agentCoreGateway"]
    assert gateway["gatewayArn"] == USER_GATEWAY.gateway_arn
    assert gateway["outboundAuth"] == {
        "oauth": {
            "providerArn": USER_GATEWAY.exchange_provider_arn,
            "scopes": ["cordin-gateway/invoke"],
            "grantType": "TOKEN_EXCHANGE",
            "customParameters": {
                "subject_token_type": ACCESS_TOKEN_TYPE,
                "audience": "cordin-gateway",
            },
        }
    }
    assert request["allowedTools"] == [
        "@user/githubv2___getAuthenticatedUser",
        "@user/githubv2___listMyRepositories",
    ]


def test_both_kinds_give_two_entries_and_selectors_per_gateway() -> None:
    request = create_request(spec(), WITH_BOTH, [SHARED_PIN, GITHUB_PIN])
    assert [e["name"] for e in request["tools"]] == ["tools", "user"]
    assert request["allowedTools"] == tool_selectors([SHARED_PIN, GITHUB_PIN])
    assert "@tools/r0123456789___getItem" in request["allowedTools"]


def test_catalog_tools_need_the_user_gateway() -> None:
    with pytest.raises(ValueError, match="per-user gateway"):
        create_request(spec(), CTX, [GITHUB_PIN])


def test_the_role_gets_the_exchange_only_when_asked() -> None:
    args: dict[str, Any] = {
        "region": "us-east-1",
        "account": "000000000000",
        "model_ids": ["us.amazon.nova-2-lite-v1:0"],
        "harness_name": CTX.harness_name,
    }
    assert "GetResourceOauth2Token" not in json.dumps(role_policy(**args))
    policy = role_policy(**args, user_gateway=USER_GATEWAY)
    statements = {s["Sid"]: s for s in policy["Statement"]}
    assert USER_GATEWAY.exchange_provider_arn in statements["TokenExchange"]["Resource"]
    assert "oauth2credentialprovider/*" not in json.dumps(statements["TokenExchange"])
    assert statements["TokenExchangeSecret"]["Resource"] == USER_GATEWAY.exchange_secret_arn
    assert f"harness_{CTX.harness_name}-*" in json.dumps(statements["TokenExchange"])


# ----------------------------------------------------------------- consent links

AUTHORIZE = (
    "https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/authorize"
    "?request_uri=urn%3Aietf%3Aparams%3Aoauth%3Arequest_uri%3Aabc123&client_id=x"
)


def elicitation(url: str) -> str:
    data = [{"mode": "url", "message": "Please login to this URL for authorization.", "url": url}]
    return (
        "MCP Elicitation required: [This request requires more information.] with data "
        + json.dumps(data)
    )


def test_an_agentcore_consent_link_is_found() -> None:
    assert consent_url(elicitation(AUTHORIZE)) == AUTHORIZE


@pytest.mark.parametrize(
    "text",
    [
        elicitation("https://evil.example.com/identities/oauth2/authorize?x=1"),
        elicitation(
            "https://bedrock-agentcore.us-east-1.amazonaws.com.evil.com/identities/oauth2/authorize?x=1"
        ),
        elicitation(
            "http://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/authorize?x=1"
        ),
        elicitation("https://bedrock-agentcore.us-east-1.amazonaws.com/other?x=1"),
        elicitation(
            "https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/authorize?x=<script>"
        ),
        # Text that merely mentions a link is not a consent request.
        f"The API returned {AUTHORIZE}",
    ],
)
def test_other_links_are_never_consent_links(text: str) -> None:
    assert consent_url(text) is None


def stream(result_text: str) -> list[dict[str, Any]]:
    return [
        {"messageStart": {"role": "assistant"}},
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {
                    "toolUse": {"toolUseId": "t1", "name": "githubv2___getAuthenticatedUser"}
                },
            }
        },
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": "{}"}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"messageStart": {"role": "user"}},
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {"toolResult": {"toolUseId": "t1", "status": "success"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolResult": [{"text": result_text}]},
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_result"}},
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Connect GitHub."}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}}},
    ]


def test_a_consent_event_points_at_the_portal_and_the_link_is_never_passed_on() -> None:
    # The portal refuses authorize links it did not start (Task 10c2 F58).
    events = list(map_harness_stream(stream(elicitation(AUTHORIZE)), portal_url=PORTAL_URL))

    [consent] = [e for e in events if isinstance(e, ConsentRequired)]
    assert (consent.connector, consent.url, consent.tool_use_id) == ("github", PORTAL_URL, "t1")
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert "bedrock-agentcore.us-east-1.amazonaws.com" not in result.preview
    assert all("request_uri" not in e.model_dump_json() for e in events)
    assert events.index(consent) < events.index(result)


def test_without_a_portal_there_is_no_consent_event_and_the_link_stays_hidden() -> None:
    events = list(map_harness_stream(stream(elicitation(AUTHORIZE))))

    assert not any(isinstance(e, ConsentRequired) for e in events)
    assert all("request_uri" not in e.model_dump_json() for e in events)


def test_an_ordinary_result_has_no_consent_event() -> None:
    events = list(map_harness_stream(stream('{"login": "octocat"}'), portal_url=PORTAL_URL))
    assert not any(isinstance(e, ConsentRequired) for e in events)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/identities/oauth2/authorize?x=1",
        # AgentCore's link, but JSON-escaped differently: still never shown (Task 10d).
        "https:\\/\\/bedrock-agentcore.us-east-1.amazonaws.com\\/identities\\/oauth2\\/authorize?x=1",
    ],
)
def test_an_elicitation_without_a_valid_link_raises_no_event_and_hides_its_text(url: str) -> None:
    events = list(map_harness_stream(stream(elicitation(url)), portal_url=PORTAL_URL))

    assert not any(isinstance(e, ConsentRequired) for e in events)
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.preview == "The member must connect this account first."


# ----------------------------------------------------------------- builder


def user_tools(control: ToolControl) -> AgentCoreUserTools:
    return AgentCoreUserTools(
        UserToolsConfig(
            gateway=USER_GATEWAY,
            gateway_id="cordin-dev-user-tools-abcdefghij",
            portal_url=PORTAL_URL,
            providers={
                "github": "arn:aws:bedrock-agentcore:us-east-1:000000000000:"
                "token-vault/default/oauth2credentialprovider/cordin-dev-github"
            },
            poll_seconds=0,
        ),
        control=control,
        sleep=lambda _: None,
    )


def test_the_catalog_target_signs_with_the_members_own_token() -> None:
    control = ToolControl()
    backend = user_tools(control)

    first = backend.ensure_target(GITHUB)
    again = backend.ensure_target(GITHUB)

    assert first == again
    [created] = control.named("create_gateway_target")
    assert created["name"] == "githubv2"
    assert created["targetConfiguration"]["mcp"]["openApiSchema"]["inlinePayload"] == (
        GITHUB.canonical_schema
    )
    [credential] = created["credentialProviderConfigurations"]
    oauth = credential["credentialProvider"]["oauthCredentialProvider"]
    assert credential["credentialProviderType"] == "OAUTH"
    assert oauth["grantType"] == "AUTHORIZATION_CODE"
    assert oauth["scopes"] == ["read:user"]
    assert oauth["defaultReturnUrl"] == f"{PORTAL_URL}/connect/callback"
    assert not backend.available(dataclasses.replace(GITHUB, id="gitlab"))


def builder_with_user_tools(control: ToolControl, iam: FakeIam) -> AgentCoreBuilder:
    return AgentCoreBuilder(
        CONFIG,
        control=control,
        iam=iam,
        logs=FakeLogs(),
        bedrock=FakeBedrock(),
        user_tools=user_tools(control),
        sleep=lambda _: None,
    )


def github_version(control: ToolControl) -> Any:
    target_id = user_tools(control).ensure_target(GITHUB)
    pin = GITHUB_PIN.model_copy(update={"target_id": target_id})
    return version().model_copy(update={"tools": [pin]})


def test_a_version_with_github_gets_the_exchange_but_no_cedar_policy() -> None:
    control, iam = ToolControl(), FakeIam()
    v = github_version(control)

    manifest, _ = builder_with_user_tools(control, iam).build(
        deployment(), v, None, frozenset(), noop
    )

    [create] = control.named("create_harness")
    assert [e["name"] for e in create["tools"]] == ["user"]
    assert control.named("create_policy") == []  # the user gateway's policy is static
    role = next(iter(iam.policies.values()))
    assert "TokenExchange" in {s["Sid"] for s in role["Statement"]}
    assert manifest.user_gateway_arn == USER_GATEWAY.gateway_arn
    assert manifest.gateway_arn is None


def test_a_version_without_github_keeps_the_exchange_while_one_is_retained() -> None:
    control, iam = ToolControl(), FakeIam()
    b = builder_with_user_tools(control, iam)

    b.build(deployment(), version(), None, frozenset(), noop, retained_user_tools=True)
    with_retained = json.dumps(iam.policies)
    b.build(deployment(), version(), None, frozenset(), noop, retained_user_tools=False)

    assert "TokenExchange" in with_retained
    assert "TokenExchange" not in json.dumps(iam.policies)


def test_github_without_the_user_gateway_fails_the_build() -> None:
    control = ToolControl()
    v = github_version(control)
    b = AgentCoreBuilder(
        CONFIG, control=control, iam=FakeIam(), logs=FakeLogs(), bedrock=FakeBedrock()
    )
    with pytest.raises(BuildError, match="per-user tool gateway"):
        b.build(deployment(), v, None, frozenset(), noop)


def test_drift_checks_the_catalog_target_and_both_gateways() -> None:
    control = ToolControl()
    v = github_version(control)
    b = builder_with_user_tools(control, FakeIam())
    manifest, record = b.build(deployment(), v, None, frozenset(), noop)
    live = deployment(manifest=manifest, endpoint="slot_a")
    live = live.model_copy(
        update={"manifest": b.promote(live, record, noop), "state": DeploymentState.LIVE}
    )
    assert record is not None
    assert b.drift(record, [(live, v)]) == []

    control.targets[v.tools[0].target_id]["targetConfiguration"] = {
        "mcp": {"openApiSchema": {"inlinePayload": "{}"}}
    }
    control.harness_versions[(record.harness_id, str(manifest.harness_version))]["tools"] = []

    resources = sorted(f.resource for f in b.drift(record, [(live, v)]))
    assert resources == ["harness version 1 tools", "target githubv2 schema"]
