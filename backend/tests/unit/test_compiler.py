"""The compiler: agent version -> harness requests (Task 9, ADR-0009)."""

import json
import re

import pytest

from cordin.domain.agents import AgentSpec
from cordin.domain.compiler import (
    HarnessContext,
    client_token,
    create_request,
    harness_name,
    request_sha256,
    role_policy,
    trust_policy,
    update_request,
)
from tests.support.agents import make_spec

CTX = HarnessContext(
    harness_name="cordin_dev_0123456789abcdef01234567",
    role_arn="arn:aws:iam::000000000000:role/cordin/dev/agents/cordin-dev-agent-x",
    discovery_url="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_x/.well-known/openid-configuration",
    allowed_clients=("bff", "invoker"),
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
        "authorizerConfiguration": {
            "customJWTAuthorizer": {
                "discoveryUrl": CTX.discovery_url,
                "allowedClients": ["bff", "invoker"],
            }
        },
        "tags": {"project": "cordin-ai", "agent": "agt_x"},
    }
    assert "additionalParams" not in json.dumps(request)


def test_update_request_sends_every_field_with_patch_wrappers() -> None:
    created = create_request(spec(), CTX)
    updated = update_request(spec(), "cordin_dev_x-AbCdE12345", CTX)

    assert updated["harnessId"] == "cordin_dev_x-AbCdE12345"
    assert updated["memory"] == {"optionalValue": {"disabled": {}}}
    assert updated["authorizerConfiguration"] == {
        "optionalValue": created["authorizerConfiguration"]
    }
    shared = set(created) - {"harnessName", "memory", "authorizerConfiguration", "tags"}
    assert {k: updated[k] for k in shared} == {k: created[k] for k in shared}
    assert "tags" not in updated
    assert "harnessName" not in updated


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


def test_client_tokens_match_the_api_pattern() -> None:
    token = client_token("dep_" + "f" * 32, "create-1")

    assert re.fullmatch(r"[a-zA-Z0-9](-*[a-zA-Z0-9]){0,256}", token)
    assert 33 <= len(token) <= 256


def test_role_policy_allows_only_retained_models_and_own_resources() -> None:
    policy = role_policy(
        region="us-east-1",
        account="000000000000",
        model_ids=["us.amazon.nova-2-lite-v1:0", "us.amazon.nova-micro-v1:0"],
        harness_name="cordin_dev_abc",
    )
    by_sid = {s["Sid"]: s for s in policy["Statement"]}

    assert by_sid["AgentModels"]["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:*::foundation-model/amazon.nova-micro-v1:0",
        "arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.amazon.nova-micro-v1:0",
    ]
    text = json.dumps(policy)
    assert "harness_cordin_dev_abc-*" in text
    for forbidden in ("iam:", "sts:", "s3:", "dynamodb:", "secretsmanager:"):
        assert forbidden not in text
    with pytest.raises(ValueError, match="at least one model"):
        role_policy(region="us-east-1", account="0", model_ids=[], harness_name="x")


def test_trust_policy_is_limited_to_this_account_and_agentcore() -> None:
    statement = trust_policy(region="us-east-1", account="000000000000")["Statement"][0]

    assert statement["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert statement["Condition"]["StringEquals"] == {"aws:SourceAccount": "000000000000"}
    assert statement["Condition"]["ArnLike"]["aws:SourceArn"] == [
        "arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/*",
        "arn:aws:bedrock-agentcore:us-east-1:000000000000:runtime/*",
    ]
