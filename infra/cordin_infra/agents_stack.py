"""AgentsStack: the limits every published agent's execution role lives within (Task 9).

The backend creates one IAM role per published agent (R2a F3: anyone holding a
harness-accepted token gets a shell with that role's credentials, so roles must be
narrow and separate). Each role is created under `AGENT_ROLE_PATH` with this permissions
boundary, so even a bug in the backend's role policy cannot grant more than:

- invoking Bedrock models (the role's own policy narrows this to the agent's model);
- writing the agent's own runtime log groups;
- invoking the shared tool gateway, where Cedar limits each agent to its own tools;
- exchanging the running member's token for the per-user tool gateway (Task 10b);
- X-Ray traces;
- fetching the harness's own workload token;
- invoking the built-in tools hook and AWS's Code Interpreter (Task 11).

Nothing here costs money. Harnesses, endpoints, roles and log groups are created by the
backend when an agent is published, and deleted with the agent.
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

from cordin_infra.config import StageConfig
from cordin_infra.tool_hook_stack import tool_hook_name
from cordin_infra.tools_stack import gateway_name
from cordin_infra.user_tools_stack import client_secret_name, exchange_provider_name


def harness_name_prefix(stage: StageConfig) -> str:
    """Harness names are `[a-zA-Z][a-zA-Z0-9_]{0,39}`: `cordin_dev_` + 24 hex."""
    return f"cordin_{stage.name}_"


def agent_role_path(stage: StageConfig) -> str:
    return f"/cordin/{stage.name}/agents/"


class AgentsStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        prefix = harness_name_prefix(stage)
        account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
        runtimes = "/aws/bedrock-agentcore/runtimes"
        logs = f"arn:aws:logs:{region}:{account}:log-group:{runtimes}/harness_{prefix}*"
        directory = (
            f"arn:aws:bedrock-agentcore:{region}:{account}:workload-identity-directory/default"
        )
        vault = f"arn:aws:bedrock-agentcore:{region}:{account}:token-vault/default"

        self.boundary = iam.ManagedPolicy(
            self,
            "AgentBoundary",
            managed_policy_name=f"cordin-{stage.name}-agent-boundary",
            description="Permissions boundary for Cordin agent execution roles",
            statements=[
                iam.PolicyStatement(
                    sid="InvokeModels",
                    actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                    resources=[
                        f"arn:aws:bedrock:{region}:{account}:inference-profile/*",
                        "arn:aws:bedrock:*::foundation-model/*",
                    ],
                ),
                iam.PolicyStatement(
                    sid="OwnLogs",
                    actions=[
                        "logs:CreateLogGroup",
                        "logs:CreateLogStream",
                        "logs:DescribeLogStreams",
                        "logs:PutLogEvents",
                    ],
                    resources=[logs, f"{logs}:log-stream:*"],
                ),
                iam.PolicyStatement(
                    sid="DescribeLogGroups",
                    actions=["logs:DescribeLogGroups"],
                    resources=[f"arn:aws:logs:{region}:{account}:log-group:*"],
                ),
                iam.PolicyStatement(
                    sid="Traces",
                    actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"],
                    resources=["*"],
                ),
                # The shared tool gateway (ToolsStack, ADR-0004a); Cedar then decides which
                # tools each agent's role may call.
                iam.PolicyStatement(
                    sid="ToolGateway",
                    actions=["bedrock-agentcore:InvokeGateway"],
                    resources=[
                        f"arn:aws:bedrock-agentcore:{region}:{account}:gateway/"
                        f"{gateway_name(stage)}-*"
                    ],
                ),
                # Per-user tools (UserToolsStack, ADR-0003 decision 4): the harness
                # exchanges the member's token at Cognito through this one provider,
                # whose client secret it must read.
                iam.PolicyStatement(
                    sid="TokenExchange",
                    actions=["bedrock-agentcore:GetResourceOauth2Token"],
                    resources=[
                        directory,
                        f"{directory}/workload-identity/harness_{prefix}*",
                        vault,
                        f"{vault}/oauth2credentialprovider/{exchange_provider_name(stage)}",
                    ],
                ),
                iam.PolicyStatement(
                    sid="TokenExchangeSecret",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        f"arn:aws:secretsmanager:{region}:{account}:secret:"
                        f"{client_secret_name(stage, 'exchange')}-*"
                    ],
                ),
                # Built-in tools (ToolHookStack, Task 11): the hook that checks each call,
                # and AWS's own Code Interpreter (no internet, no role: Task 11 F74).
                iam.PolicyStatement(
                    sid="ToolHook",
                    actions=["lambda:InvokeFunction"],
                    resources=[
                        f"arn:aws:lambda:{region}:{account}:function:{tool_hook_name(stage)}"
                    ],
                ),
                iam.PolicyStatement(
                    sid="ManagedCodeInterpreter",
                    actions=[
                        "bedrock-agentcore:StartCodeInterpreterSession",
                        "bedrock-agentcore:StopCodeInterpreterSession",
                        "bedrock-agentcore:GetCodeInterpreterSession",
                        "bedrock-agentcore:ListCodeInterpreterSessions",
                        "bedrock-agentcore:InvokeCodeInterpreter",
                    ],
                    resources=[
                        f"arn:aws:bedrock-agentcore:{region}:aws:code-interpreter/"
                        "aws.codeinterpreter.v1"
                    ],
                ),
                iam.PolicyStatement(
                    sid="OwnWorkloadToken",
                    actions=[
                        "bedrock-agentcore:GetWorkloadAccessToken",
                        "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                    ],
                    resources=[directory, f"{directory}/workload-identity/harness_{prefix}*"],
                ),
            ],
        )

        cdk.CfnOutput(self, "AgentBoundaryArn", value=self.boundary.managed_policy_arn)
        cdk.CfnOutput(self, "AgentRolePath", value=agent_role_path(stage))
        cdk.CfnOutput(self, "HarnessNamePrefix", value=prefix)

        cdk.Validations.of(self.boundary).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM5",
                reason="A permissions boundary, not a grant. Wildcards cover every agent's "
                "own resources by name prefix (models, log groups, workload identities); "
                "each agent role's own policy names its exact model and harness. X-Ray "
                "trace APIs have no resource-level permissions.",
            )
        )
