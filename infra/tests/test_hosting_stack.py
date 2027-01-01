"""HostingStack and CertificateStack template tests (Task 15b, ADR-0017)."""

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from aws_cdk.assertions import Match, Template

from app import build_app
from cordin_infra import hosting_stack
from cordin_infra.certificate_stack import CertificateStack
from cordin_infra.hosting_stack import HostingStack
from tests.package import stand_in_package, stand_in_site

BACKEND_CONFIG = Path(__file__).resolve().parents[2] / "backend/src/cordin/core/config.py"
API, WORKER = "cordin-dev-api", "cordin-dev-worker"


def stacks() -> dict[str, Any]:
    app = build_app({"lambda_package": stand_in_package(), "web_site": stand_in_site()})
    return {child.node.id: child for child in app.node.children}


@pytest.fixture(scope="module")
def template() -> Template:
    stack = stacks()["cordin-dev-app"]
    assert isinstance(stack, HostingStack)
    assert stack.termination_protection is True
    return Template.from_stack(stack)


def resources(template: Template, kind: str) -> Mapping[str, Mapping[str, Any]]:
    return template.find_resources(kind)


def function(template: Template, name: str) -> dict[str, Any]:
    (found,) = (
        r["Properties"]
        for r in resources(template, "AWS::Lambda::Function").values()
        if r["Properties"]["FunctionName"] == name
    )
    props: dict[str, Any] = found
    return props


def role_of(template: Template, name: str) -> tuple[list[str], dict[str, list[str]]]:
    """The managed policies a function's role attaches, and its own statements' actions."""
    ((logical, role),) = (
        (key, r["Properties"])
        for key, r in resources(template, "AWS::IAM::Role").items()
        if r["Properties"].get("RoleName") == name
    )
    managed = [json.dumps(arn) for arn in role.get("ManagedPolicyArns", [])]
    statements: dict[str, list[str]] = {}
    for policy in resources(template, "AWS::IAM::Policy").values():
        if {"Ref": logical} in policy["Properties"]["Roles"]:
            for index, s in enumerate(policy["Properties"]["PolicyDocument"]["Statement"]):
                actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
                statements[s.get("Sid", f"statement-{index}")] = actions
    return managed, statements


# ------------------------------------------------------------------ roles


def test_the_api_cannot_create_roles_or_harnesses(template: Template) -> None:
    managed, statements = role_of(template, API)

    assert len(managed) == 2
    assert any("BackendData" in arn for arn in managed)
    assert any("BackendDenies" in arn for arn in managed)
    assert not any("BackendAgents" in arn for arn in managed)
    own = [action for actions in statements.values() for action in actions]
    assert not [a for a in own if a.startswith("iam:")]
    assert {a for a in own if a.startswith("bedrock-agentcore:")} == {
        "bedrock-agentcore:GetHarness",
        "bedrock-agentcore:InvokeHarness",
        "bedrock-agentcore:GetAgentRuntime",
        "bedrock-agentcore:GetAgentRuntimeEndpoint",
        "bedrock-agentcore:InvokeAgentRuntime",
        "bedrock-agentcore:StopRuntimeSession",
    }
    assert "dynamodb:Scan" not in own
    assert statements["TellTheOwner"] == ["sns:Publish"]


def test_the_worker_publishes_and_keeps_the_denies(template: Template) -> None:
    managed, statements = role_of(template, WORKER)

    assert len(managed) == 3
    assert any("BackendAgents" in arn for arn in managed)
    assert any("BackendDenies" in arn for arn in managed)
    assert "dynamodb:Scan" in statements["AppTable"]
    assert statements["TellTheOwner"] == ["sns:Publish"]


# ------------------------------------------------------------------ functions


def test_every_setting_named_for_the_functions_exists(template: Template) -> None:
    """The backend ignores an environment variable it does not know."""
    fields = set(re.findall(r"^    ([a-z_]+):", BACKEND_CONFIG.read_text(), re.MULTILINE))
    for name in (API, WORKER):
        variables = function(template, name)["Environment"]["Variables"]
        ours = [key for key in variables if key.startswith("CORDIN_")]
        assert ours, name
        assert not [k for k in ours if k.removeprefix("CORDIN_").lower() not in fields]
        assert variables["CORDIN_ENV"] == "prod"
        assert variables["CORDIN_AUTH_REDIRECT_URI"] == "https://app.cordin.tech/auth/callback"
        assert variables["CORDIN_SIGN_IN_PAGE_URL"] == "https://app.cordin.tech/login"


def test_time_limits_fit_inside_each_other(template: Template) -> None:
    api, worker = function(template, API), function(template, WORKER)
    [queue] = [
        r["Properties"]
        for r in resources(template, "AWS::SQS::Queue").values()
        if r["Properties"]["QueueName"] == "cordin-dev-jobs"
    ]

    assert hosting_stack.RUN_CAP_SECONDS < api["Timeout"] == 900
    assert hosting_stack.REPLY_CAP_SECONDS < 300  # API Gateway's silence limit
    assert hosting_stack.KEEPALIVE_SECONDS < 300
    assert hosting_stack.EVALUATION_BUDGET_SECONDS < worker["Timeout"] == 1800
    assert queue["VisibilityTimeout"] >= worker["Timeout"]


def test_the_api_streams_through_the_web_adapter(template: Template) -> None:
    api = function(template, API)

    assert api["Handler"] == "run.sh"
    assert api["Layers"] == [hosting_stack.WEB_ADAPTER_LAYER]
    assert api["Environment"]["Variables"]["AWS_LWA_INVOKE_MODE"] == "response_stream"
    methods = resources(template, "AWS::ApiGateway::Method").values()
    assert len(methods) == 2  # the root and everything under it
    for method in methods:
        integration = method["Properties"]["Integration"]
        assert integration["ResponseTransferMode"] == "STREAM"
        assert integration["TimeoutInMillis"] == 900_000
        assert "response-streaming-invocations" in json.dumps(integration["Uri"])


def test_the_worker_takes_one_job_at_a_time_two_at_once(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Lambda::EventSourceMapping",
        {"BatchSize": 1, "ScalingConfig": {"MaximumConcurrency": 2}},
    )


def test_lost_jobs_and_drift_are_checked_on_a_schedule(template: Template) -> None:
    schedules = {
        r["Properties"]["ScheduleExpression"]: json.loads(r["Properties"]["Target"]["Input"])
        for r in resources(template, "AWS::Scheduler::Schedule").values()
    }

    assert schedules == {
        "rate(10 minutes)": {"task": "sweep"},
        "cron(30 3 * * ? *)": {"task": "daily_check"},
    }


# ------------------------------------------------------------------ front door and data


def test_the_only_way_in_is_the_rate_limited_custom_address(template: Template) -> None:
    template.has_resource_properties(
        "AWS::ApiGateway::RestApi",
        {"DisableExecuteApiEndpoint": True, "BinaryMediaTypes": ["*/*"]},
    )
    template.has_resource_properties(
        "AWS::ApiGateway::Stage",
        {
            "MethodSettings": [
                Match.object_like({"ThrottlingRateLimit": 10, "ThrottlingBurstLimit": 20})
            ]
        },
    )
    template.has_resource_properties(
        "AWS::ApiGateway::DomainName",
        {"DomainName": "api.cordin.tech", "SecurityPolicy": "TLS_1_2"},
    )


def test_the_table_matches_the_code_and_cannot_be_deleted(template: Template) -> None:
    [table] = resources(template, "AWS::DynamoDB::Table").values()
    props = table["Properties"]

    assert table["DeletionPolicy"] == "Retain"
    assert props["DeletionProtectionEnabled"] is True
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert props["TimeToLiveSpecification"]["AttributeName"] == "expires_at_epoch"
    assert [(k["AttributeName"], k["KeyType"]) for k in props["KeySchema"]] == [
        ("PK", "HASH"),
        ("SK", "RANGE"),
    ]


def test_the_certificate_is_validated_by_a_dns_record() -> None:
    stack = stacks()["cordin-dev-certificate"]
    assert isinstance(stack, CertificateStack)

    Template.from_stack(stack).has_resource_properties(
        "AWS::CertificateManager::Certificate",
        {"DomainName": "api.cordin.tech", "ValidationMethod": "DNS"},
    )
