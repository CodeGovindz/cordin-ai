"""ToolHookStack: the hook function reads only its rules table (Task 11)."""

import json
import uuid
from dataclasses import replace
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.config import DEV, REGION
from cordin_infra.tool_hook_stack import CODE, ToolHookStack


def synth() -> Template:
    app = cdk.App()
    stack = ToolHookStack(app, "t-hook", stage=DEV, env=cdk.Environment(region=REGION))
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def template() -> Template:
    return synth()


def only(template: Template, kind: str) -> dict[str, Any]:
    (resource,) = template.find_resources(kind).values()
    props: dict[str, Any] = resource["Properties"]
    return props


def test_the_function_may_only_read_its_rules_and_write_its_logs(template: Template) -> None:
    (policy,) = template.find_resources("AWS::IAM::Policy").values()
    statements = {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements) == {"ReadRules", "OwnLogs"}
    assert statements["ReadRules"]["Action"] == "dynamodb:GetItem"
    assert "Rules" in json.dumps(statements["ReadRules"]["Resource"])
    assert set(statements["OwnLogs"]["Action"]) == {"logs:CreateLogStream", "logs:PutLogEvents"}


def test_the_rules_table_outlives_the_stack(template: Template) -> None:
    (table,) = template.find_resources("AWS::DynamoDB::Table").values()
    assert table["DeletionPolicy"] == "Retain"
    props = table["Properties"]
    assert props["TableName"] == "cordin-dev-tool-rules"
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True
    assert "TimeToLiveSpecification" not in props  # rules never expire


def test_the_function_is_named_for_the_agent_boundary(template: Template) -> None:
    fn = only(template, "AWS::Lambda::Function")
    assert fn["FunctionName"] == "cordin-dev-tool-hook"
    assert fn["Timeout"] < 10  # within the hook's own 10 s, so a slow call is a clean deny
    # Task 11 F75: at 128 MB a cold start timed out and the call was denied.
    assert fn["MemorySize"] >= 512
    assert set(fn["Environment"]["Variables"]) == {"RULES_TABLE"}


def test_outputs(template: Template) -> None:
    assert {"ToolHookArn", "ToolRulesTableName"} <= set(template.to_json()["Outputs"])


def test_bytecode_beside_the_handler_does_not_change_the_deployed_code() -> None:
    before = only(synth(), "AWS::Lambda::Function")["Code"]
    cache = CODE / "__pycache__"
    # A name of its own: overlapping test runs share this folder (Task 11).
    stray = cache / f"cordin_probe_{uuid.uuid4().hex}.cpython-312.pyc"
    cache.mkdir(exist_ok=True)
    stray.write_bytes(b"not code")
    try:
        assert only(synth(), "AWS::Lambda::Function")["Code"] == before
    finally:
        stray.unlink()


def test_other_stages_get_their_own_names() -> None:
    app = cdk.App()
    stage = replace(DEV, name="prod")
    stack = ToolHookStack(app, "t-prod", stage=stage, env=cdk.Environment(region=REGION))
    fn = only(Template.from_stack(stack), "AWS::Lambda::Function")
    assert fn["FunctionName"] == "cordin-prod-tool-hook"
