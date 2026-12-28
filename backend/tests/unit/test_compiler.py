"""The compiler: agent version -> harness requests (Task 9, ADR-0009)."""

import json
import re
from dataclasses import replace

import pytest

from cordin.domain.agents import AgentSpec
from cordin.domain.compiler import (
    HarnessContext,
    UserGateway,
    client_token,
    create_request,
    deployment_harness_name,
    harness_family,
    harness_name,
    request_sha256,
    role_policy,
    trust_policy,
)
from cordin.domain.lifecycle import PinnedTool
from tests.support.agents import make_spec

CTX = HarnessContext(
    harness_name="cordin_dev_0123456789abcdef01234567",
    role_arn="arn:aws:iam::000000000000:role/cordin/dev/agents/cordin-dev-agent-x",
    discovery_url="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_x/.well-known/openid-configuration",
    member_client_id="bff",
    workspace_id="ws-aaaaaaaaaaaaaaaaaaaaaaaa",
    tags={"project": "cordin-ai", "agent": "agt_x"},
)


def spec() -> AgentSpec:
    return make_spec(
        instructions="Triage tickets.",
        model={
            "provider": "bedrock",
            "model_id": "us.amazon.nova-2-lite-v1:0",
            "inference": {"max_tokens": 700, "temperature": 0.2},
        },
        limits={"max_iterations": 6, "max_tokens_per_run": 9000, "timeout_seconds": 120},
    )


def test_create_request_is_explicit_about_everything() -> None:
    request = create_request(spec(), CTX)

    assert request == {
        "harnessName": CTX.harness_name,
        "executionRoleArn": CTX.role_arn,
        "model": {
            "bedrockModelConfig": {
                "modelId": "us.amazon.nova-2-lite-v1:0",
                "maxTokens": 700,
                "temperature": 0.2,
            }
        },
        "systemPrompt": [{"text": "Triage tickets."}],
        "tools": [],
        "allowedTools": [],  # F32: omitted would mean the default set, with shell
        "hooks": [],  # Task 11: always sent, so an older version's hook never lingers
        "maxIterations": 6,
        "maxTokens": 9000,
        "timeoutSeconds": 120,
        "environment": {
            "agentCoreRuntimeEnvironment": {
                "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 60, "maxLifetime": 960},
                "networkConfiguration": {"networkMode": "PUBLIC"},
            }
        },
        "memory": {"disabled": {}},
        "tags": {"project": "cordin-ai", "agent": "agt_x"},
    }
    assert "additionalParams" not in json.dumps(request)


def test_per_user_connectors_require_the_members_token_for_this_workspace() -> None:
    """Every other agent has no authorizer, so only AWS sign-in reaches it (F64)."""
    github = PinnedTool(
        gateway="user",
        connector_id="github",
        revision=1,
        target_name="githubv2",
        target_id="T1",
        schema_sha256="0" * 64,
        operations=["getAuthenticatedUser"],
    )
    ctx = replace(
        CTX,
        user_gateway=UserGateway(
            gateway_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/u",
            exchange_provider_arn="arn:provider",
            exchange_secret_arn="arn:secret",
            audience="https://gateway.example/mcp",
        ),
    )
    request = create_request(spec(), ctx, [github])
    assert request["authorizerConfiguration"] == {
        "customJWTAuthorizer": {
            "discoveryUrl": CTX.discovery_url,
            "allowedClients": ["bff"],
            "customClaims": [
                {
                    "inboundTokenClaimName": "cordin_workspace",
                    "inboundTokenClaimValueType": "STRING",
                    "authorizingClaimMatchValue": {
                        "claimMatchOperator": "EQUALS",
                        "claimMatchValue": {"matchValueString": CTX.workspace_id},
                    },
                }
            ],
        }
    }


def test_request_hash_is_stable_and_ignores_the_idempotency_token() -> None:
    a = create_request(spec(), CTX)
    b = {**create_request(spec(), CTX), "clientToken": "x" * 40}

    assert request_sha256(a) == request_sha256(b)
    assert request_sha256(a) != request_sha256(create_request(make_spec(), CTX))


def test_harness_names_fit_the_limit() -> None:
    name = harness_name("cordin_dev_", "agt_" + "ab" * 16)

    assert name == "cordin_dev_" + "ab" * 12
    assert re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", name)
    with pytest.raises(ValueError, match="not an agent ID"):
        harness_name("cordin_dev_", "not-an-agent")


def test_each_deployment_has_its_own_harness_name_in_the_agents_family() -> None:
    agent = harness_name("cordin_prod_", "agt_" + "ab" * 16)
    name = deployment_harness_name(agent, "dep_" + "0123abcd" * 4)
    assert harness_family(agent) == "cordin_prod_" + "ab" * 8 + "_"
    assert name == harness_family(agent) + "0123abcd"
    assert re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", name)


def test_client_tokens_match_the_api_pattern() -> None:
    token = client_token("dep_" + "f" * 32, "create-1")

    assert re.fullmatch(r"[a-zA-Z0-9](-*[a-zA-Z0-9]){0,256}", token)
    assert 33 <= len(token) <= 256


def test_role_policy_allows_only_retained_models_and_own_resources() -> None:
    policy = role_policy(
        region="us-east-1",
        account="000000000000",
        model_ids=["us.amazon.nova-2-lite-v1:0", "us.amazon.nova-micro-v1:0"],
        harness_family="cordin_dev_abc_",
    )
    by_sid = {s["Sid"]: s for s in policy["Statement"]}

    assert by_sid["AgentModels"]["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:*::foundation-model/amazon.nova-micro-v1:0",
        "arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.amazon.nova-micro-v1:0",
    ]
    text = json.dumps(policy)
    assert "harness_cordin_dev_abc_*" in text
    for forbidden in ("iam:", "sts:", "s3:", "dynamodb:", "secretsmanager:"):
        assert forbidden not in text
    with pytest.raises(ValueError, match="at least one model"):
        role_policy(region="us-east-1", account="0", model_ids=[], harness_family="x")


def test_trust_policy_is_limited_to_this_account_and_agentcore() -> None:
    statement = trust_policy(region="us-east-1", account="000000000000")["Statement"][0]

    assert statement["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert statement["Condition"]["StringEquals"] == {"aws:SourceAccount": "000000000000"}
    assert statement["Condition"]["ArnLike"]["aws:SourceArn"] == [
        "arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/*",
        "arn:aws:bedrock-agentcore:us-east-1:000000000000:runtime/*",
    ]
