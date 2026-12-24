"""ToolHookStack: the `before_tool_call` hook for agents' built-in tools (Task 11, ADR-0011).

Each harness version with built-in tools names this function in its hook, together with
a rules name (`cordin_<sha256>`). The backend writes the rules to the table before the
harness version that names them, and never changes or deletes an item, so a retained or
rolled-back version always finds its own rules. The function may only read that table
and write its own logs. Agent roles may invoke it (AgentsStack boundary).

Cost: Lambda free tier (one invocation per built-in tool call, 512 MB, a few
milliseconds warm); the table is on demand and holds a few hundred bytes per distinct
rule set.
"""

from pathlib import Path
from typing import Any, Final

import aws_cdk as cdk
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from cordin_infra.config import StageConfig

CODE: Final = Path(__file__).resolve().parents[1] / "lambda" / "tool_hook"


def tool_hook_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-tool-hook"


def tool_rules_table_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-tool-rules"


class ToolHookStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        name = tool_hook_name(stage)
        log_group = logs.LogGroup(
            self,
            "Logs",
            log_group_name=f"/aws/lambda/{name}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        # Retained: harness versions keep naming rules after this stack is replaced.
        self.rules_table = dynamodb.Table(
            self,
            "Rules",
            table_name=tool_rules_table_name(stage),
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        role = iam.Role(
            self,
            "Role",
            role_name=name,
            description="Cordin built-in tools hook: read tool rules, own logs",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadRules",
                actions=["dynamodb:GetItem"],
                resources=[self.rules_table.table_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="OwnLogs",
                actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                resources=[f"{log_group.log_group_arn}:*"],
            )
        )
        self.function = lambda_.Function(
            self,
            "Function",
            function_name=name,
            description="Allows only the built-in tools an agent version lists (Cordin)",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.lambda_handler",
            # Tests import the handler and leave bytecode beside it; keep it out of the zip.
            code=lambda_.Code.from_asset(str(CODE), exclude=["__pycache__", "*.pyc"]),
            # Lambda's CPU share grows with memory; 128 MB made a cold start time out (F75).
            memory_size=512,
            timeout=cdk.Duration.seconds(5),  # the hook waits up to 10 s, then denies
            role=role,
            log_group=log_group,
            environment={"RULES_TABLE": self.rules_table.table_name},
        )
        cdk.CfnOutput(self, "ToolHookArn", value=self.function.function_arn)
        cdk.CfnOutput(self, "ToolRulesTableName", value=self.rules_table.table_name)
        cdk.Validations.of(role).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM5",
                reason="Log streams of the function's own log group only; their names are "
                "chosen by Lambda at run time.",
            )
        )
        cdk.Validations.of(self.function).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-L1",
                reason="Python 3.12 is the backend's runtime; moved with it.",
            )
        )
