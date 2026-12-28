"""BackendStack template tests: what the backend may do, and what it never may."""

import json
from dataclasses import replace
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.backend_stack import COMMAND_ACTIONS, UPDATE_ACTIONS, BackendStack
from cordin_infra.config import DEV, REGION, StageConfig

POOL_ARN = "arn:aws:cognito-idp:us-east-1:000000000000:userpool/us-east-1_x"


def synth(stage: StageConfig) -> Template:
    app = cdk.App()
    stack = BackendStack(
        app,
        "test-backend",
        stage=stage,
        user_pool_arn=POOL_ARN,
        env=cdk.Environment(region=REGION),
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def template() -> Template:
    return synth(DEV)


def policy(template: Template, name: str = "cordin-dev-backend-denies") -> dict[str, Any]:
    (found,) = (
        r["Properties"]
        for r in template.find_resources("AWS::IAM::ManagedPolicy").values()
        if r["Properties"]["ManagedPolicyName"] == name
    )
    props: dict[str, Any] = found
    return props


def allowed(template: Template) -> dict[str, dict[str, Any]]:
    """The role's allow statements by Sid."""
    return {
        s["Sid"]: s
        for name in ("cordin-dev-backend-agents", "cordin-dev-backend-data")
        for s in policy(template, name)["PolicyDocument"]["Statement"]
    }


def actions(statement: dict[str, Any]) -> list[str]:
    found = statement["Action"]
    return [found] if isinstance(found, str) else list(found)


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


def test_the_denies_cover_the_user_and_the_role(template: Template) -> None:
    assert policy(template)["Users"] == ["cordin-dev"]
    assert "Groups" not in policy(template)
    (role,) = template.find_resources("AWS::IAM::Role").values()
    attached = json.dumps(role["Properties"]["ManagedPolicyArns"])
    assert "BackendDenies" in attached
    assert len(role["Properties"]["ManagedPolicyArns"]) == 3


def test_only_the_backend_user_may_assume_the_role(template: Template) -> None:
    (role,) = template.find_resources("AWS::IAM::Role").values()
    assert role["Properties"]["RoleName"] == "cordin-dev-backend"
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert ":user/cordin-dev" in json.dumps(trust["Principal"])
    assert trust["Action"] == "sts:AssumeRole"


def test_no_statement_grants_a_whole_service(template: Template) -> None:
    for sid, statement in allowed(template).items():
        assert statement["Effect"] == "Allow"
        assert not [a for a in actions(statement) if a.endswith("*")], sid


def test_only_listing_and_query_calls_reach_every_resource(template: Template) -> None:
    everywhere = {sid for sid, s in allowed(template).items() if s["Resource"] == "*"}
    assert everywhere == {
        "ListHarnesses",
        "FindLogGroups",
        "QueryResults",
        "FindAndCreateKnowledgeBases",
    }


def test_agent_roles_are_created_only_inside_the_boundary(template: Template) -> None:
    statements = allowed(template)
    create = statements["CreateBoundedAgentRoles"]
    assert sorted(actions(create)) == ["iam:CreateRole", "iam:PutRolePolicy"]
    assert "cordin-dev-agent-boundary" in json.dumps(create["Condition"])
    for sid, statement in statements.items():
        if any(a.startswith("iam:") for a in actions(statement)):
            resource = json.dumps(statement["Resource"])
            assert "role/cordin" in resource, sid
    assert statements["PassAgentRoles"]["Condition"] == {
        "StringEquals": {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"}
    }


def test_new_harnesses_must_carry_cordins_tags(template: Template) -> None:
    statement = allowed(template)["NewHarness"]
    assert sorted(actions(statement)) == [
        "bedrock-agentcore:CreateHarness",
        "bedrock-agentcore:TagResource",
    ]
    # The literal `harness/*` AWS checks for a harness with no ID yet, and no other.
    assert json.dumps(statement["Resource"]).count(":harness/${*}") == 1
    assert statement["Condition"] == {
        "StringEquals": {"aws:RequestTag/project": "cordin-ai", "aws:RequestTag/stage": "dev"}
    }


def test_a_new_harness_runtime_must_carry_cordins_tags_too(template: Template) -> None:
    statement = allowed(template)["NewHarnessRuntime"]
    assert json.dumps(statement["Resource"]).count(":runtime/${*}") == 1
    assert statement["Condition"] == allowed(template)["NewHarness"]["Condition"]


def test_it_cannot_run_commands_or_update_a_harness(template: Template) -> None:
    granted = {a for s in allowed(template).values() for a in actions(s)}
    assert not granted & {*COMMAND_ACTIONS, *UPDATE_ACTIONS}


def test_a_stage_without_a_backend_user_attaches_nothing() -> None:
    found = synth(replace(DEV, backend_user=None))
    assert "Users" not in policy(found)
    found.resource_count_is("AWS::IAM::Role", 0)
