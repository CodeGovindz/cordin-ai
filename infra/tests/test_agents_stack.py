"""AgentsStack template tests: the permissions boundary for agent execution roles."""

import json
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.agents_stack import AgentsStack, agent_role_path, harness_name_prefix
from cordin_infra.config import DEV, REGION


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App()
    stack = AgentsStack(app, "test-agents", stage=DEV, env=cdk.Environment(region=REGION))
    return Template.from_stack(stack)


def boundary(template: Template) -> dict[str, Any]:
    (policy,) = template.find_resources("AWS::IAM::ManagedPolicy").values()
    props: dict[str, Any] = policy["Properties"]
    return props


def statements(template: Template) -> dict[str, dict[str, Any]]:
    return {s["Sid"]: s for s in boundary(template)["PolicyDocument"]["Statement"]}


def test_boundary_is_the_only_resource(template: Template) -> None:
    assert set(template.to_json()["Resources"]) == set(
        template.find_resources("AWS::IAM::ManagedPolicy")
    )
    assert boundary(template)["ManagedPolicyName"] == "cordin-dev-agent-boundary"


def test_boundary_allows_only_the_agent_runtime_actions(template: Template) -> None:
    actions = {a for s in statements(template).values() for a in s["Action"]} | {
        s["Action"] for s in statements(template).values() if isinstance(s["Action"], str)
    }
    actions = {a for a in actions if isinstance(a, str) and len(a) > 1}
    assert actions == {
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream",
        "logs:CreateLogGroup",
        "logs:CreateLogStream",
        "logs:DescribeLogStreams",
        "logs:PutLogEvents",
        "logs:DescribeLogGroups",
        "xray:PutTraceSegments",
        "xray:PutTelemetryRecords",
        "bedrock-agentcore:GetWorkloadAccessToken",
        "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
        "bedrock-agentcore:InvokeGateway",
    }
    assert all(s["Effect"] == "Allow" for s in statements(template).values())


def test_no_shell_iam_or_data_access(template: Template) -> None:
    """R2a F3: an agent's shell has its role's credentials. The boundary caps them."""
    text = json.dumps(boundary(template)["PolicyDocument"])
    for forbidden in ("iam:", "sts:", "s3:", "dynamodb:", "secretsmanager:", '"*:*"'):
        assert forbidden not in text


def test_logs_and_workload_tokens_are_limited_to_cordin_harnesses(template: Template) -> None:
    prefix = harness_name_prefix(DEV)
    for sid in ("OwnLogs", "OwnWorkloadToken"):
        resources = json.dumps(statements(template)[sid]["Resource"])
        assert f"harness_{prefix}*" in resources


def test_outputs(template: Template) -> None:
    outputs = template.to_json()["Outputs"]
    assert {"AgentBoundaryArn", "AgentRolePath", "HarnessNamePrefix"} <= set(outputs)
    assert outputs["AgentRolePath"]["Value"] == agent_role_path(DEV) == "/cordin/dev/agents/"
    assert outputs["HarnessNamePrefix"]["Value"] == "cordin_dev_"
