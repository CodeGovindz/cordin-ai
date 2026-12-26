"""ToolsStack template tests: the shared tool gateway (Task 10, ADR-0004a)."""

import json
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.config import DEV, REGION
from cordin_infra.tools_stack import ToolsStack


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App()
    stack = ToolsStack(app, "test-tools", stage=DEV, env=cdk.Environment(region=REGION))
    return Template.from_stack(stack)


def gateway_role(template: Template) -> dict[str, Any]:
    roles: list[dict[str, Any]] = [
        r["Properties"] for r in template.find_resources("AWS::IAM::Role").values()
    ]
    (role,) = [r for r in roles if r["RoleName"] == "cordin-dev-tools-gateway"]
    return role


def only(template: Template, kind: str) -> dict[str, Any]:
    (resource,) = template.find_resources(kind).values()
    props: dict[str, Any] = resource["Properties"]
    return props


def role_statements(template: Template) -> dict[str, dict[str, Any]]:
    (policy,) = template.find_resources("AWS::IAM::Policy").values()
    return {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}


def test_gateway_uses_iam_inbound_and_an_enforcing_policy_engine(template: Template) -> None:
    gateway = only(template, "AWS::BedrockAgentCore::Gateway")
    assert gateway["Name"] == "cordin-dev-tools"
    assert gateway["AuthorizerType"] == "AWS_IAM"
    assert gateway["ProtocolType"] == "MCP"
    assert gateway["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"
    assert "ExceptionLevel" not in gateway  # no debug detail in tool errors
    assert only(template, "AWS::BedrockAgentCore::PolicyEngine")["Name"] == "cordin_dev_tools"


def test_no_policies_are_created_here(template: Template) -> None:
    """Default deny until the backend writes a policy for a published agent."""
    template.resource_count_is("AWS::BedrockAgentCore::Policy", 0)
    template.resource_count_is("AWS::BedrockAgentCore::GatewayTarget", 0)


def test_gateway_role_trusts_only_agentcore_for_this_gateway(template: Template) -> None:
    role = gateway_role(template)
    statement = role["AssumeRolePolicyDocument"]["Statement"][0]
    assert statement["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert "aws:SourceAccount" in statement["Condition"]["StringEquals"]
    assert "gateway/cordin-dev-tools-*" in json.dumps(statement["Condition"]["ArnLike"])


def test_gateway_role_reads_only_connector_secrets_and_providers(template: Template) -> None:
    statements = role_statements(template)
    assert set(statements) == {
        "WorkloadToken",
        "ConnectorApiKeys",
        "ConnectorSecrets",
        "PolicyEngine",
        "Knowledge",
    }
    secrets = json.dumps(statements["ConnectorSecrets"]["Resource"])
    assert "secret:cordin/dev/connectors/*" in secrets
    providers = json.dumps(statements["ConnectorApiKeys"]["Resource"])
    assert "apikeycredentialprovider/cordin-dev-*" in providers
    text = json.dumps(statements)
    for forbidden in ("iam:", "s3:", "dynamodb:", "lambda:", '"*"'):
        assert forbidden not in text


def test_the_gateway_searches_only_knowledge_bases_cordin_tagged(template: Template) -> None:
    statement = role_statements(template)["Knowledge"]
    assert sorted(statement["Action"]) == ["bedrock:GetKnowledgeBase", "bedrock:Retrieve"]
    assert "knowledge-base/*" in json.dumps(statement["Resource"])
    assert statement["Condition"] == {"StringEquals": {"aws:ResourceTag/cordin:knowledge": "dev"}}


def test_knowledge_bases_get_a_role_that_can_do_nothing(template: Template) -> None:
    roles = [r["Properties"] for r in template.find_resources("AWS::IAM::Role").values()]
    (role,) = [r for r in roles if r["RoleName"] == "cordin-dev-knowledge"]
    statement = role["AssumeRolePolicyDocument"]["Statement"][0]
    assert statement["Principal"] == {"Service": "bedrock.amazonaws.com"}
    assert "knowledge-base/*" in json.dumps(statement["Condition"]["ArnLike"])
    assert "aws:SourceAccount" in statement["Condition"]["StringEquals"]
    assert "Policies" not in role
    assert "ManagedPolicyArns" not in role
    # The one policy of the stack belongs to the gateway role.
    template.resource_count_is("AWS::IAM::Policy", 1)


def test_outputs(template: Template) -> None:
    outputs = template.to_json()["Outputs"]
    assert {
        "ToolsGatewayArn",
        "ToolsGatewayId",
        "ToolsGatewayUrl",
        "ToolsPolicyEngineId",
        "ConnectorSecretPrefix",
        "CredentialProviderPrefix",
        "KnowledgeRoleArn",
    } <= set(outputs)
    assert outputs["ConnectorSecretPrefix"]["Value"] == "cordin/dev/connectors/"
