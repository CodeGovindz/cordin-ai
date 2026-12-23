"""Tools in compiled harness requests and Cedar policies (Task 10, ADR-0004a)."""

import dataclasses
import json

import pytest

from cordin.domain.compiler import (
    MAX_POLICY_STATEMENT,
    assumed_role_arn,
    block_policy_name,
    block_policy_statement,
    create_request,
    role_policy,
    tool_policy_name,
    tool_policy_statement,
    tool_selectors,
    update_request,
)
from cordin.domain.lifecycle import PinnedTool
from tests.unit.test_compiler import CTX, spec

GATEWAY = "arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/cordin-dev-tools-abcdefghij"
TOOLS = [
    PinnedTool(
        connector_id="con_" + "1" * 24,
        revision=2,
        target_name="r0123456789",
        target_id="T000000001",
        schema_sha256="0" * 64,
        operations=["listItems", "getItem"],
    ),
    PinnedTool(
        connector_id="con_" + "2" * 24,
        revision=1,
        target_name="rabcdefabcd",
        target_id="T000000002",
        schema_sha256="1" * 64,
        operations=["send"],
    ),
]
WITH_GATEWAY = dataclasses.replace(CTX, gateway_arn=GATEWAY)
ROLE = assumed_role_arn("000000000000", "cordin-dev-agent-0123456789abcdef01234567")


def test_tools_become_one_gateway_entry_and_exact_selectors() -> None:
    request = create_request(spec(), WITH_GATEWAY, TOOLS)

    assert request["tools"] == [
        {
            "type": "agentcore_gateway",
            "name": "tools",
            "config": {"agentCoreGateway": {"gatewayArn": GATEWAY, "outboundAuth": {"awsIam": {}}}},
        }
    ]
    assert request["allowedTools"] == [
        "@tools/r0123456789___getItem",
        "@tools/r0123456789___listItems",
        "@tools/rabcdefabcd___send",
    ]
    assert not any("*" in s for s in request["allowedTools"])


def test_an_update_without_tools_removes_the_gateway() -> None:
    request = update_request(spec(), "h-AbCdE12345", WITH_GATEWAY, [])
    assert (request["tools"], request["allowedTools"]) == ([], [])


def test_tools_need_the_gateway() -> None:
    with pytest.raises(ValueError, match="gateway"):
        create_request(spec(), CTX, TOOLS)


def test_the_role_may_call_the_gateway_only_when_one_is_configured() -> None:
    args = {
        "region": "us-east-1",
        "account": "000000000000",
        "model_ids": ["us.amazon.nova-2-lite-v1:0"],
        "harness_name": CTX.harness_name,
    }
    without = json.dumps(role_policy(**args))  # type: ignore[arg-type]
    with_gateway = role_policy(**args, gateway_arn=GATEWAY)  # type: ignore[arg-type]

    assert "InvokeGateway" not in without
    [statement] = [s for s in with_gateway["Statement"] if s["Sid"] == "ToolGateway"]
    assert statement == {
        "Sid": "ToolGateway",
        "Effect": "Allow",
        "Action": "bedrock-agentcore:InvokeGateway",
        "Resource": GATEWAY,
    }


def test_the_policy_permits_exactly_the_versions_operations_to_its_role() -> None:
    statement = tool_policy_statement(principal_arn=ROLE, gateway_arn=GATEWAY, tools=TOOLS)

    assert statement == (
        "permit(\n"
        '  principal == AgentCore::IamEntity::"arn:aws:sts::000000000000:assumed-role/'
        'cordin-dev-agent-0123456789abcdef01234567",\n'
        "  action in [\n"
        '    AgentCore::Action::"r0123456789___getItem",\n'
        '    AgentCore::Action::"r0123456789___listItems",\n'
        '    AgentCore::Action::"rabcdefabcd___send"\n'
        "  ],\n"
        f'  resource == AgentCore::Gateway::"{GATEWAY}"\n'
        ");"
    )
    selectors = [s.removeprefix("@tools/") for s in tool_selectors(TOOLS)]
    assert all(f'"{a}"' in statement for a in selectors)


def test_the_principal_has_no_path_or_session() -> None:
    assert (
        ROLE == "arn:aws:sts::000000000000:assumed-role/cordin-dev-agent-0123456789abcdef01234567"
    )


def test_the_largest_spec_fits_in_one_policy() -> None:
    """5 connectors x 20 operations of 40 characters (AgentSpec's limits)."""
    biggest = [
        PinnedTool(
            connector_id=f"con_{i:024d}",
            revision=1,
            target_name=f"r{i:010d}",
            target_id=f"T{i:09d}",
            schema_sha256="0" * 64,
            operations=[f"op{j:02d}" + "x" * 36 for j in range(20)],
        )
        for i in range(5)
    ]
    statement = tool_policy_statement(principal_arn=ROLE, gateway_arn=GATEWAY, tools=biggest)
    assert len(statement) < MAX_POLICY_STATEMENT


@pytest.mark.parametrize(
    "bad",
    [
        {"principal_arn": 'arn:aws:sts::0:assumed-role/x" || true || "'},
        {"gateway_arn": "arn:aws:bedrock-agentcore:us-east-1:0:gateway/x\n);permit(principal"},
    ],
)
def test_nothing_that_needs_escaping_reaches_a_policy(bad: dict[str, str]) -> None:
    args = {"principal_arn": ROLE, "gateway_arn": GATEWAY, "tools": TOOLS, **bad}
    with pytest.raises(ValueError, match="unexpected"):
        tool_policy_statement(**args)  # type: ignore[arg-type]


def test_a_policy_needs_an_operation() -> None:
    with pytest.raises(ValueError, match="at least one"):
        tool_policy_statement(principal_arn=ROLE, gateway_arn=GATEWAY, tools=[])


def test_policy_names_fit_the_limit() -> None:
    name = tool_policy_name("cordin_dev_0123456789abcdef01234567", 999_999)
    assert name == "cordin_dev_0123456789abcdef01234567_v999999"
    assert len(name) <= 48


def test_a_block_forbids_the_actions_to_every_caller() -> None:
    statement = block_policy_statement(
        gateway_arn=GATEWAY, actions=["r0123456789___getItem", "rabcdefabcd___getItem"]
    )
    assert statement.startswith("forbid(\n  principal,\n")
    assert '"r0123456789___getItem"' in statement
    assert f'resource == AgentCore::Gateway::"{GATEWAY}"' in statement
    assert block_policy_name("con_" + "a" * 24) == "block_" + "a" * 24
    with pytest.raises(ValueError, match="at least one"):
        block_policy_statement(gateway_arn=GATEWAY, actions=[])
    with pytest.raises(ValueError, match="unexpected"):
        block_policy_statement(gateway_arn=GATEWAY, actions=['x"]; permit(principal'])
