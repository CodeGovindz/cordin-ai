"""ToolFilterStack and its wiring into both tool gateways (Task 10c)."""

import json
import uuid
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.auth_stack import AuthStack
from cordin_infra.config import DEV, REGION
from cordin_infra.tool_filter_stack import CODE, ToolFilterStack
from cordin_infra.tools_stack import ToolsStack
from cordin_infra.user_tools_stack import UserToolsStack


@pytest.fixture(scope="module")
def templates() -> dict[str, Template]:
    app = cdk.App()
    env = cdk.Environment(region=REGION)
    auth = AuthStack(app, "t-auth", stage=DEV, env=env)
    flt = ToolFilterStack(app, "t-filter", stage=DEV, env=env)
    tools = ToolsStack(app, "t-tools", stage=DEV, tool_filter=flt.function, env=env)
    user = UserToolsStack(app, "t-user", stage=DEV, auth=auth, tool_filter=flt.function, env=env)
    return {
        n: Template.from_stack(s) for n, s in (("filter", flt), ("tools", tools), ("user", user))
    }


def test_the_function_reads_tool_gateways_and_only_consumes_reconnect_flags(
    templates: dict[str, Template],
) -> None:
    (fn,) = templates["filter"].find_resources("AWS::Lambda::Function").values()
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["GATEWAY_NAMES"] == "cordin-dev-tools,cordin-dev-user-tools"
    assert env["MAX_RESULT_BYTES"] == "20000"
    (policy,) = templates["filter"].find_resources("AWS::IAM::Policy").values()
    statements = {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements) == {"ListGateways", "ReadTargets", "TakeReconnect", "OwnLogs"}
    take = statements.pop("TakeReconnect")
    assert take["Action"] == "dynamodb:DeleteItem"  # read-and-remove in one call
    assert "Reconnect" in json.dumps(take["Resource"])
    text = json.dumps(statements)
    for forbidden in ("secretsmanager:", "GetResource", "Invoke", "dynamodb:", "s3:", '"*"'):
        assert forbidden not in text
    assert "RECONNECT_TABLE" in env


def test_reconnect_flags_expire_and_are_kept_in_their_own_table(
    templates: dict[str, Template],
) -> None:
    (table,) = templates["filter"].find_resources("AWS::DynamoDB::Table").values()
    props = table["Properties"]
    assert props["TableName"] == "cordin-dev-reconnect"
    assert props["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["KeySchema"] == [{"AttributeName": "pk", "KeyType": "HASH"}]


@pytest.mark.parametrize(("stack", "headers"), [("tools", False), ("user", True)])
def test_both_gateways_run_it_on_requests_and_responses(
    templates: dict[str, Template], stack: str, headers: bool
) -> None:
    (gateway,) = templates[stack].find_resources("AWS::BedrockAgentCore::Gateway").values()
    [config] = gateway["Properties"]["InterceptorConfigurations"]
    assert config["InterceptionPoints"] == ["REQUEST", "RESPONSE"]
    # Only the per-user gateway passes headers: the member's token names who asked to
    # reconnect (Task 10c2). The shared gateway's interceptor never sees a token.
    assert config["InputConfiguration"] == {"PassRequestHeaders": headers}
    policies: list[dict[str, Any]] = [
        s
        for p in templates[stack].find_resources("AWS::IAM::Policy").values()
        for s in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    assert any(
        s["Action"] == "lambda:InvokeFunction" or "lambda:InvokeFunction" in s["Action"]
        for s in policies
    )


def function_code(template: Template) -> dict[str, Any]:
    (fn,) = template.find_resources("AWS::Lambda::Function").values()
    code: dict[str, Any] = fn["Properties"]["Code"]
    return code


def test_bytecode_beside_the_handler_does_not_change_the_deployed_code() -> None:
    """Tests import the handler, which leaves `__pycache__` in the asset folder (Task 10d)."""

    def synth() -> dict[str, Any]:
        app = cdk.App()
        stack = ToolFilterStack(app, "t-asset", stage=DEV, env=cdk.Environment(region=REGION))
        return function_code(Template.from_stack(stack))

    cache = CODE / "__pycache__"
    # A name of its own: overlapping test runs share this folder (Task 11).
    stray = cache / f"cordin_probe_{uuid.uuid4().hex}.cpython-312.pyc"
    before = synth()
    cache.mkdir(exist_ok=True)
    stray.write_bytes(b"not code")
    try:
        assert synth() == before
    finally:
        stray.unlink()


def test_the_function_sets_no_baggage(templates: dict[str, Template]) -> None:
    (fn,) = templates["filter"].find_resources("AWS::Lambda::Function").values()
    assert "NEUTRAL_BAGGAGE" not in fn["Properties"]["Environment"]["Variables"]
