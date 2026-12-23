"""ToolFilterStack: the interceptor Lambda both tool gateways run (Task 10c, ADR-0004c).

It trims each tool result to the fields its operation declares and caps it at 20 KB,
and replaces the Baggage header toward targets that allowlist it. Its role can only read
Cordin's tool gateways and their targets, and write its own logs. It never sees request
headers (`passRequestHeaders` is off), so it never sees a token.

Cost: Lambda free tier (two invocations per tool call, 256 MB, a few milliseconds).
"""

from pathlib import Path
from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from cordin_infra.config import StageConfig

CODE = Path(__file__).resolve().parents[1] / "lambda" / "tool_filter"
MAX_RESULT_BYTES = 20_000


def interceptors(function: lambda_.IFunction) -> list[Any]:
    """REQUEST and RESPONSE on one function, without request headers."""
    return [
        agentcore.CfnGateway.GatewayInterceptorConfigurationProperty(
            interceptor=agentcore.CfnGateway.InterceptorConfigurationProperty(
                lambda_=agentcore.CfnGateway.LambdaInterceptorConfigurationProperty(
                    arn=function.function_arn
                )
            ),
            interception_points=["REQUEST", "RESPONSE"],
            input_configuration=agentcore.CfnGateway.InterceptorInputConfigurationProperty(
                pass_request_headers=False
            ),
        )
    ]


class ToolFilterStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        # Imported here: both gateway stacks import interceptors from this module.
        from cordin_infra.auth_stack import user_tools_gateway_name
        from cordin_infra.tools_stack import gateway_name

        account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
        gateways = [gateway_name(stage), user_tools_gateway_name(stage)]
        arn = f"arn:aws:bedrock-agentcore:{region}:{account}:gateway"

        log_group = logs.LogGroup(
            self,
            "Logs",
            log_group_name=f"/aws/lambda/cordin-{stage.name}-tool-filter",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        role = iam.Role(
            self,
            "Role",
            role_name=f"cordin-{stage.name}-tool-filter",
            description="Cordin tool-filter interceptor: read tool gateway targets, own logs",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ListGateways",
                actions=["bedrock-agentcore:ListGateways"],
                resources=[f"{arn}/*"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadTargets",
                actions=[
                    "bedrock-agentcore:ListGatewayTargets",
                    "bedrock-agentcore:GetGatewayTarget",
                ],
                resources=[f"{arn}/{name}-*" for name in gateways],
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
            function_name=f"cordin-{stage.name}-tool-filter",
            description="Trims tool results to declared fields and caps them (Cordin)",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(str(CODE)),
            memory_size=256,
            timeout=cdk.Duration.seconds(10),
            role=role,
            log_group=log_group,
            environment={
                "GATEWAY_NAMES": ",".join(gateways),
                "MAX_RESULT_BYTES": str(MAX_RESULT_BYTES),
                "NEUTRAL_BAGGAGE": "cordin=1",
            },
        )
        cdk.CfnOutput(self, "ToolFilterArn", value=self.function.function_arn)

        cdk.Validations.of(role).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM5",
                reason="ListGateways has no narrower resource; target reads name Cordin's two "
                "tool gateways by prefix (their IDs have random suffixes); log streams of "
                "the function's own log group.",
            )
        )
        cdk.Validations.of(self.function).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-L1",
                reason="Python 3.12 is the backend's runtime; moved with it.",
            )
        )
