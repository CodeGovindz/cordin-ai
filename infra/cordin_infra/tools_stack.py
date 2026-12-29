"""ToolsStack: the shared tool gateway for shared-credential connectors (Task 10).

ADR-0004a: the gateway uses IAM inbound authorization. Each published agent calls it
with its own execution role (SigV4), so Cedar sees the agent's role as the principal and
one policy per agent lists exactly the tools that agent may call. Default deny: a caller
with no policy (another agent, the backend, anyone) sees and calls nothing.

- The policy engine runs in ENFORCE mode. Per-agent policies are written by the backend
  when it builds an agent (ADR-0009); this stack creates none.
- Web connector targets call the fetch function (WebFetchStack, ADR-0012).
- Knowledge connector targets search knowledge bases the backend creates (ADR-0013). The
  gateway role may search only those tagged for this stage. The knowledge bases use a
  role with no permissions: their documents are sent inline, and AWS hosts the model.
- Gateway targets (one per connector revision) and API key credential providers (one per
  connector) are created by the backend. A connector's key lives in Secrets Manager
  under `cordin/<stage>/connectors/`, and the gateway role can read only those secrets.

Idle cost: none. Calls cost $5 per million tool calls and $25 per million policy checks.
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from constructs import Construct

from cordin_infra.config import StageConfig
from cordin_infra.tool_filter_stack import interceptors

MCP_VERSIONS = ["2025-03-26", "2025-11-25"]


def gateway_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-tools"


def connector_secret_prefix(stage: StageConfig) -> str:
    return f"cordin/{stage.name}/connectors/"


def credential_provider_prefix(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-"


class ToolsStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        tool_filter: lambda_.IFunction | None = None,
        web_fetch: lambda_.IFunction | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
        name = gateway_name(stage)
        agentcore_arn = f"arn:aws:bedrock-agentcore:{region}:{account}"
        directory = f"{agentcore_arn}:workload-identity-directory/default"
        # The gateway's ID is its name plus a random suffix; wildcards on that prefix
        # avoid a cycle between the role and the gateway that uses it.
        gateway_arns = f"{agentcore_arn}:gateway/{name}-*"
        workload = f"{directory}/workload-identity/{name}-*"
        engine_name = f"cordin_{stage.name}_tools"

        self.engine = agentcore.CfnPolicyEngine(
            self,
            "PolicyEngine",
            name=engine_name,
            description="Per-agent tool permissions for Cordin agents (ADR-0004a)",
        )

        self.role = iam.Role(
            self,
            "GatewayRole",
            role_name=f"cordin-{stage.name}-tools-gateway",
            description="Service role of the Cordin tool gateway",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {"aws:SourceArn": gateway_arns},
                },
            ),
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="WorkloadToken",
                actions=[
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                resources=[directory, workload],
            )
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="ConnectorApiKeys",
                actions=["bedrock-agentcore:GetResourceApiKey"],
                resources=[
                    directory,
                    workload,
                    f"{agentcore_arn}:token-vault/default",
                    f"{agentcore_arn}:token-vault/default/apikeycredentialprovider/"
                    f"{credential_provider_prefix(stage)}*",
                ],
            )
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="ConnectorSecrets",
                actions=["secretsmanager:GetSecretValue"],
                resources=[
                    f"arn:aws:secretsmanager:{region}:{account}:secret:"
                    f"{connector_secret_prefix(stage)}*"
                ],
            )
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="PolicyEngine",
                actions=[
                    "bedrock-agentcore:GetPolicyEngine",
                    "bedrock-agentcore:AuthorizeAction",
                    "bedrock-agentcore:PartiallyAuthorizeActions",
                ],
                resources=[self.engine.attr_policy_engine_arn, gateway_arns],
            )
        )

        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="Knowledge",
                actions=["bedrock:Retrieve", "bedrock:GetKnowledgeBase"],
                resources=[f"arn:aws:bedrock:{region}:{account}:knowledge-base/*"],
                # Task 12 F84: only knowledge bases Cordin tagged for this stage.
                conditions={"StringEquals": {"aws:ResourceTag/cordin:knowledge": stage.name}},
            )
        )
        knowledge = self.knowledge_role = iam.Role(
            self,
            "KnowledgeRole",
            role_name=f"cordin-{stage.name}-knowledge",
            description="Role of Cordin's managed knowledge bases (no permissions)",
            assumed_by=iam.ServicePrincipal(
                "bedrock.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:aws:bedrock:{region}:{account}:knowledge-base/*"
                    },
                },
            ),
        )
        cdk.CfnOutput(self, "KnowledgeRoleArn", value=knowledge.role_arn)
        self.gateway = agentcore.CfnGateway(
            self,
            "Gateway",
            name=name,
            description="Cordin tool gateway for shared-credential connectors",
            role_arn=self.role.role_arn,
            protocol_type="MCP",
            protocol_configuration=agentcore.CfnGateway.GatewayProtocolConfigurationProperty(
                mcp=agentcore.CfnGateway.MCPGatewayConfigurationProperty(
                    supported_versions=MCP_VERSIONS
                )
            ),
            authorizer_type="AWS_IAM",
            interceptor_configurations=interceptors(tool_filter) if tool_filter else None,
            policy_engine_configuration=agentcore.CfnGateway.GatewayPolicyEngineConfigurationProperty(
                arn=self.engine.attr_policy_engine_arn, mode="ENFORCE"
            ),
        )
        self.gateway.node.add_dependency(self.role)
        if tool_filter is not None:
            tool_filter.grant_invoke(self.role)  # the gateway runs the interceptor (Task 10c)
        if web_fetch is not None:
            web_fetch.grant_invoke(self.role)  # web connector targets call it (Task 11b)

        cdk.CfnOutput(self, "ToolsGatewayArn", value=self.gateway.attr_gateway_arn)
        cdk.CfnOutput(self, "ToolsGatewayId", value=self.gateway.attr_gateway_identifier)
        cdk.CfnOutput(self, "ToolsGatewayUrl", value=self.gateway.attr_gateway_url)
        cdk.CfnOutput(self, "ToolsPolicyEngineId", value=self.engine.attr_policy_engine_id)
        cdk.CfnOutput(self, "ConnectorSecretPrefix", value=connector_secret_prefix(stage))
        cdk.CfnOutput(self, "CredentialProviderPrefix", value=credential_provider_prefix(stage))

        cdk.Validations.of(self.role).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM5",
                reason="Wildcards name only Cordin's own resources by prefix: the gateway "
                "(its ID has a random suffix), its workload identity, connector credential "
                "providers, connector secrets and tagged knowledge bases, which the backend "
                "creates at run time.",
            )
        )
