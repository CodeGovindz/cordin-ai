"""WebFetchStack: the `fetch` tool of web connectors (Task 11b, ADR-0012).

The shared tool gateway calls this function for every web connector target (ToolsStack
grants its role the invoke). The backend writes each target's hosts to the table before it
creates the target. The function may only read that table and write its own logs; it is
not in a VPC, so it has no private network to reach.

Cost: Lambda free tier (one invocation per fetch, 512 MB, a second or two); the table is
on demand and holds one small item per web connector revision.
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

CODE: Final = Path(__file__).resolve().parents[1] / "lambda" / "web_fetch"


def web_fetch_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-web-fetch"


def web_hosts_table_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-web-hosts"


class WebFetchStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        name = web_fetch_name(stage)
        log_group = logs.LogGroup(
            self,
            "Logs",
            log_group_name=f"/aws/lambda/{name}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        # Retained: gateway targets keep naming their hosts after this stack is replaced.
        self.hosts_table = dynamodb.Table(
            self,
            "Hosts",
            table_name=web_hosts_table_name(stage),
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
            description="Cordin web fetch tool: read web hosts, own logs",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadHosts",
                actions=["dynamodb:GetItem"],
                resources=[self.hosts_table.table_arn],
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
            description="Reads https pages on a web connector's listed hosts (Cordin)",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(str(CODE), exclude=["__pycache__", "*.pyc"]),
            memory_size=512,
            timeout=cdk.Duration.seconds(20),  # the function stops fetching after 15 s
            role=role,
            log_group=log_group,
            environment={"HOSTS_TABLE": self.hosts_table.table_name},
        )
        cdk.CfnOutput(self, "WebFetchArn", value=self.function.function_arn)
        cdk.CfnOutput(self, "WebHostsTableName", value=self.hosts_table.table_name)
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
