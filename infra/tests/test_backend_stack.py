"""BackendStack template tests: what the backend's own identity may never do."""

from dataclasses import replace
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.backend_stack import COMMAND_ACTIONS, UPDATE_ACTIONS, BackendStack
from cordin_infra.config import DEV, REGION, StageConfig


def synth(stage: StageConfig) -> Template:
    app = cdk.App()
    stack = BackendStack(app, "test-backend", stage=stage, env=cdk.Environment(region=REGION))
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def template() -> Template:
    return synth(DEV)


def policy(template: Template) -> dict[str, Any]:
    (found,) = template.find_resources("AWS::IAM::ManagedPolicy").values()
    props: dict[str, Any] = found["Properties"]
    return props


def test_the_policy_only_denies_commands_and_harness_updates(template: Template) -> None:
    commands, updates = policy(template)["PolicyDocument"]["Statement"]
    assert (commands["Effect"], updates["Effect"]) == ("Deny", "Deny")
    assert (
        sorted(commands["Action"])
        == sorted(COMMAND_ACTIONS)
        == [
            "bedrock-agentcore:InvokeAgentRuntimeCommand",
            "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
        ]
    )
    assert (
        sorted(updates["Action"])
        == sorted(UPDATE_ACTIONS)
        == [
            "bedrock-agentcore:UpdateAgentRuntime",
            "bedrock-agentcore:UpdateHarness",
        ]
    )
    assert commands["Resource"] == updates["Resource"] == "*"
    assert policy(template)["ManagedPolicyName"] == "cordin-dev-backend-denies"
    # Changing it would replace the policy, which its fixed name forbids.
    assert policy(template)["Description"] == (
        "Cordin backend: never the AgentCore Runtime command APIs"
    )


def test_it_is_attached_to_the_stage_backend_user_and_nothing_else(template: Template) -> None:
    assert policy(template)["Users"] == ["cordin-dev"]
    assert "Roles" not in policy(template)
    assert "Groups" not in policy(template)
    assert set(template.to_json()["Resources"]) == set(
        template.find_resources("AWS::IAM::ManagedPolicy")
    )


def test_a_stage_without_a_backend_user_attaches_nothing() -> None:
    props = policy(synth(replace(DEV, backend_user=None)))
    assert "Users" not in props
