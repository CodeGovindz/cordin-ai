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
    role = only(template, "AWS::IAM::Role")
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
    }
    secrets = json.dumps(statements["ConnectorSecrets"]["Resource"])
    assert "secret:cordin/dev/connectors/*" in secrets
    providers = json.dumps(statements["ConnectorApiKeys"]["Resource"])
    assert "apikeycredentialprovider/cordin-dev-*" in providers
    text = json.dumps(statements)
    for forbidden in ("iam:", "s3:", "dynamodb:", "lambda:", '"*"'):
        assert forbidden not in text


def test_outputs(template: Template) -> None:
    outputs = template.to_json()["Outputs"]
    assert {
        "ToolsGatewayArn",
        "ToolsGatewayId",
        "ToolsGatewayUrl",
        "ToolsPolicyEngineId",
        "ConnectorSecretPrefix",
        "CredentialProviderPrefix",
    } <= set(outputs)
    assert outputs["ConnectorSecretPrefix"]["Value"] == "cordin/dev/connectors/"
