"""WebFetchStack, and the shared gateway calling it (Task 11b)."""

import json
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.config import DEV, REGION
from cordin_infra.tools_stack import ToolsStack
from cordin_infra.web_fetch_stack import WebFetchStack


@pytest.fixture(scope="module")
def templates() -> dict[str, Template]:
    app = cdk.App()
    env = cdk.Environment(region=REGION)
    web = WebFetchStack(app, "t-web", stage=DEV, env=env)
    tools = ToolsStack(app, "t-tools", stage=DEV, web_fetch=web.function, env=env)
    return {"web": Template.from_stack(web), "tools": Template.from_stack(tools)}


def only(template: Template, kind: str) -> dict[str, Any]:
    (resource,) = template.find_resources(kind).values()
    return dict(resource)


def test_the_function_may_only_read_its_hosts_and_write_its_logs(
    templates: dict[str, Template],
) -> None:
    policy = only(templates["web"], "AWS::IAM::Policy")["Properties"]
    statements = {s["Sid"]: s for s in policy["PolicyDocument"]["Statement"]}
    assert set(statements) == {"ReadHosts", "OwnLogs"}
    assert statements["ReadHosts"]["Action"] == "dynamodb:GetItem"
    assert "Hosts" in json.dumps(statements["ReadHosts"]["Resource"])


def test_the_function_is_outside_any_vpc(templates: dict[str, Template]) -> None:
    props = only(templates["web"], "AWS::Lambda::Function")["Properties"]
    assert "VpcConfig" not in props
    assert props["FunctionName"] == "cordin-dev-web-fetch"
    assert props["Timeout"] == 20
    assert set(props["Environment"]["Variables"]) == {"HOSTS_TABLE"}


def test_the_hosts_table_outlives_the_stack(templates: dict[str, Template]) -> None:
    table = only(templates["web"], "AWS::DynamoDB::Table")
    assert table["DeletionPolicy"] == "Retain"
    assert table["Properties"]["TableName"] == "cordin-dev-web-hosts"
    assert "TimeToLiveSpecification" not in table["Properties"]


def test_the_shared_gateway_role_may_invoke_the_function(templates: dict[str, Template]) -> None:
    policies = templates["tools"].find_resources("AWS::IAM::Policy")
    invoke = [
        s
        for p in policies.values()
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if "lambda:InvokeFunction" in json.dumps(s["Action"])
    ]
    assert len(invoke) == 1
    assert "Function" in json.dumps(invoke[0]["Resource"])


def test_outputs(templates: dict[str, Template]) -> None:
    outputs = templates["web"].to_json()["Outputs"]
    assert {"WebFetchArn", "WebHostsTableName"} <= set(outputs)
