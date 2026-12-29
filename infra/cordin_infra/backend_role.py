"""The backend's own role: what it needs to run, and nothing else (Task 15, ADR-0016).

Each statement matches calls in `backend/src`, plus the ones AgentCore makes with the
caller's permissions while it creates or deletes a harness (seen in CloudTrail). Resources
are named by the stage's prefixes; IDs that AWS chooses are wildcards. The command APIs
and harness updates stay denied by BackendStack's policy.
"""

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

from cordin_infra.agents_stack import agent_role_path, harness_name_prefix
from cordin_infra.auth_stack import user_tools_gateway_name
from cordin_infra.config import PROJECT_TAG, StageConfig
from cordin_infra.memory_stack import memory_name
from cordin_infra.tool_filter_stack import reconnect_table_name
from cordin_infra.tool_hook_stack import tool_rules_table_name
from cordin_infra.tools_stack import (
    connector_secret_prefix,
    credential_provider_prefix,
    gateway_name,
)
from cordin_infra.web_fetch_stack import web_hosts_table_name


def backend_role_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-backend"


def _allow(
    sid: str,
    actions: list[str],
    resources: list[str],
    conditions: dict[str, dict[str, str]] | None = None,
) -> iam.PolicyStatement:
    return iam.PolicyStatement(sid=sid, actions=actions, resources=resources, conditions=conditions)


def agent_statements(stage: StageConfig) -> list[iam.PolicyStatement]:
    """Publishing: harnesses, their roles and logs."""
    account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
    core = f"arn:aws:bedrock-agentcore:{region}:{account}"
    prefix = harness_name_prefix(stage)
    harnesses = f"{core}:harness/{prefix}*"
    runtimes = f"{core}:runtime/harness_{prefix}*"
    directory = f"{core}:workload-identity-directory/default"
    groups = (
        f"arn:aws:logs:{region}:{account}:log-group:"
        f"/aws/bedrock-agentcore/runtimes/harness_{prefix}*"
    )
    roles = f"arn:aws:iam::{account}:role{agent_role_path(stage)}*"
    boundary = f"arn:aws:iam::{account}:policy/cordin-{stage.name}-agent-boundary"
    bounded = {"StringEquals": {"iam:PermissionsBoundary": boundary}}
    # AgentCore copies the harness's tags to what it creates for it.
    ours = {
        "StringEquals": {
            "aws:RequestTag/project": PROJECT_TAG,
            "aws:RequestTag/stage": stage.name,
        }
    }
    return [
        _allow("ListHarnesses", ["bedrock-agentcore:ListHarnesses"], ["*"]),
        # A harness that does not exist yet has no ID: IAM checks `harness/*`. `${*}`
        # matches that literal request only, and the tags must be Cordin's.
        _allow(
            "NewHarness",
            ["bedrock-agentcore:CreateHarness", "bedrock-agentcore:TagResource"],
            [f"{core}:harness/${{*}}"],
            ours,
        ),
        _allow(
            "NewHarnessRuntime",
            [
                "bedrock-agentcore:CreateAgentRuntime",
                "bedrock-agentcore:CreateAgentRuntimeEndpoint",
                "bedrock-agentcore:TagResource",
            ],
            [f"{core}:runtime/${{*}}"],
            ours,
        ),
        _allow(
            "Harnesses",
            [
                "bedrock-agentcore:GetHarness",
                "bedrock-agentcore:DeleteHarness",
                "bedrock-agentcore:InvokeHarness",
                "bedrock-agentcore:TagResource",
            ],
            [harnesses],
        ),
        # AgentCore makes these with the caller's permissions for a harness.
        _allow(
            "HarnessRuntimes",
            [
                "bedrock-agentcore:CreateAgentRuntimeEndpoint",
                "bedrock-agentcore:GetAgentRuntime",
                "bedrock-agentcore:GetAgentRuntimeEndpoint",
                "bedrock-agentcore:DeleteAgentRuntime",
                "bedrock-agentcore:DeleteAgentRuntimeEndpoint",
                "bedrock-agentcore:InvokeAgentRuntime",
                "bedrock-agentcore:StopRuntimeSession",
                "bedrock-agentcore:TagResource",
            ],
            [runtimes, f"{runtimes}/runtime-endpoint/*", harnesses],
        ),
        _allow(
            "HarnessIdentities",
            [
                "bedrock-agentcore:CreateWorkloadIdentity",
                "bedrock-agentcore:DeleteWorkloadIdentity",
                "bedrock-agentcore:TagResource",
            ],
            [directory, f"{directory}/workload-identity/harness_{prefix}*"],
        ),
        _allow(
            "CreateBoundedAgentRoles",
            ["iam:CreateRole", "iam:PutRolePolicy"],
            [roles],
            bounded,
        ),
        _allow(
            "AgentRoles",
            [
                "iam:GetRole",
                "iam:DeleteRole",
                "iam:DeleteRolePolicy",
                "iam:UpdateAssumeRolePolicy",
                "iam:TagRole",
            ],
            [roles],
        ),
        # A role that does not exist yet has no path, so IAM matches it by name alone.
        _allow(
            "FindAgentRole",
            ["iam:GetRole"],
            [f"arn:aws:iam::{account}:role/cordin-{stage.name}-agent-*"],
        ),
        _allow(
            "PassAgentRoles",
            ["iam:PassRole"],
            [roles],
            {"StringEquals": {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"}},
        ),
        _allow("FindLogGroups", ["logs:DescribeLogGroups"], ["*"]),
        _allow(
            "HarnessLogs",
            [
                "logs:PutRetentionPolicy",
                "logs:DeleteLogGroup",
                "logs:StartQuery",
            ],
            [groups, f"{groups}:*"],
        ),
        # Scoring a test case reads the spans and the harness's log records.
        _allow(
            "QuerySpans",
            ["logs:StartQuery"],
            [f"arn:aws:logs:{region}:{account}:log-group:aws/spans:*"],
        ),
        _allow("QueryResults", ["logs:GetQueryResults"], ["*"]),
        _allow(
            "Score",
            ["bedrock-agentcore:Evaluate"],
            [f"{core}:evaluator/Builtin.GoalSuccessRate"],
        ),
    ]


def invoke_statements(stage: StageConfig) -> list[iam.PolicyStatement]:
    """What the hosted API needs of harnesses: run them and read them for drift. It gets
    this instead of `agent_statements`, so it can create no role or harness (ADR-0017)."""
    account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
    core = f"arn:aws:bedrock-agentcore:{region}:{account}"
    prefix = harness_name_prefix(stage)
    harnesses = f"{core}:harness/{prefix}*"
    runtimes = f"{core}:runtime/harness_{prefix}*"
    return [
        _allow(
            "RunHarnesses",
            ["bedrock-agentcore:GetHarness", "bedrock-agentcore:InvokeHarness"],
            [harnesses],
        ),
        _allow(
            "RunRuntimes",
            [
                "bedrock-agentcore:GetAgentRuntime",
                "bedrock-agentcore:GetAgentRuntimeEndpoint",
                "bedrock-agentcore:InvokeAgentRuntime",
                "bedrock-agentcore:StopRuntimeSession",
            ],
            [runtimes, f"{runtimes}/runtime-endpoint/*", harnesses],
        ),
    ]


def data_statements(stage: StageConfig, *, user_pool_arn: str) -> list[iam.PolicyStatement]:
    """Connectors, knowledge, memory, sign-in and models."""
    account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
    core = f"arn:aws:bedrock-agentcore:{region}:{account}"
    gateways = [
        f"{core}:gateway/{gateway_name(stage)}-*",
        f"{core}:gateway/{user_tools_gateway_name(stage)}-*",
    ]
    engines = f"{core}:policy-engine/cordin_{stage.name}_*"
    vault = f"{core}:token-vault/default"
    directory = f"{core}:workload-identity-directory/default"
    secrets = f"arn:aws:secretsmanager:{region}:{account}:secret:"
    bases = f"arn:aws:bedrock:{region}:{account}:knowledge-base/*"
    tables = f"arn:aws:dynamodb:{region}:{account}:table/"
    tagged = "aws:ResourceTag/cordin:knowledge"
    return [
        _allow(
            "GatewayTargets",
            [
                "bedrock-agentcore:GetGateway",
                "bedrock-agentcore:CreateGatewayTarget",
                "bedrock-agentcore:GetGatewayTarget",
                "bedrock-agentcore:ListGatewayTargets",
                "bedrock-agentcore:DeleteGatewayTarget",
            ],
            gateways,
        ),
        _allow(
            "ToolPolicies",
            [
                "bedrock-agentcore:GetPolicyEngine",
                "bedrock-agentcore:CreatePolicy",
                "bedrock-agentcore:GetPolicy",
                "bedrock-agentcore:ListPolicies",
                "bedrock-agentcore:UpdatePolicy",
                "bedrock-agentcore:DeletePolicy",
            ],
            [engines, f"{engines}/policy/*"],
        ),
        _allow(
            "PoliciesOnGateways",
            ["bedrock-agentcore:ManageResourceScopedPolicy"],
            [*gateways, engines, f"{engines}/policy/*"],
        ),
        # AWS validates a tool policy by resolving its actions on the gateway, which
        # needs this on the caller. Cedar still permits the backend no tool.
        _allow(
            "ValidateToolPolicies",
            ["bedrock-agentcore:InvokeGateway"],
            [f"{core}:gateway/{gateway_name(stage)}-*"],
        ),
        _allow(
            "ApiKeyProviders",
            [
                "bedrock-agentcore:CreateTokenVault",
                "bedrock-agentcore:CreateApiKeyCredentialProvider",
                "bedrock-agentcore:GetApiKeyCredentialProvider",
                "bedrock-agentcore:UpdateApiKeyCredentialProvider",
                "bedrock-agentcore:DeleteApiKeyCredentialProvider",
                "bedrock-agentcore:TagResource",
            ],
            [
                vault,
                f"{vault}/apikeycredentialprovider/{credential_provider_prefix(stage)}*",
                directory,
            ],
        ),
        _allow(
            "ConnectorSecrets",
            [
                "secretsmanager:CreateSecret",
                "secretsmanager:PutSecretValue",
                "secretsmanager:GetSecretValue",
                "secretsmanager:DeleteSecret",
                "secretsmanager:TagResource",
            ],
            [
                f"{secrets}{connector_secret_prefix(stage)}*",
                # AgentCore Identity keeps a provider's key in a secret of its own.
                f"{secrets}bedrock-agentcore-identity!default/apikey/"
                f"{credential_provider_prefix(stage)}*",
            ],
        ),
        _allow(
            "FindAndCreateKnowledgeBases",
            ["bedrock:ListKnowledgeBases", "bedrock:CreateKnowledgeBase"],
            ["*"],
        ),
        _allow(
            "KnowledgeBases",
            [
                "bedrock:GetKnowledgeBase",
                "bedrock:CreateDataSource",
                "bedrock:GetDataSource",
                "bedrock:ListDataSources",
                "bedrock:IngestKnowledgeBaseDocuments",
                "bedrock:StartIngestionJob",
                "bedrock:GetKnowledgeBaseDocuments",
                "bedrock:ListKnowledgeBaseDocuments",
                "bedrock:DeleteKnowledgeBaseDocuments",
                "bedrock:TagResource",
            ],
            [bases],
        ),
        _allow(
            "DeleteOwnKnowledgeBases",
            ["bedrock:DeleteKnowledgeBase"],
            [bases],
            {"StringEquals": {tagged: stage.name}},
        ),
        _allow(
            "PassKnowledgeRole",
            ["iam:PassRole"],
            [f"arn:aws:iam::{account}:role/cordin-{stage.name}-knowledge"],
            {"StringEquals": {"iam:PassedToService": "bedrock.amazonaws.com"}},
        ),
        _allow(
            "Models",
            ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            [
                f"arn:aws:bedrock:{region}:{account}:inference-profile/us.*",
                "arn:aws:bedrock:*::foundation-model/*",
            ],
        ),
        _allow(
            "ModelDetails",
            ["bedrock:GetFoundationModel"],
            [f"arn:aws:bedrock:{region}::foundation-model/*"],
        ),
        _allow(
            "Memory",
            [
                "bedrock-agentcore:RetrieveMemoryRecords",
                "bedrock-agentcore:ListMemoryRecords",
                "bedrock-agentcore:BatchDeleteMemoryRecords",
                "bedrock-agentcore:CreateEvent",
                "bedrock-agentcore:ListEvents",
                "bedrock-agentcore:DeleteEvent",
                "bedrock-agentcore:ListSessions",
                "bedrock-agentcore:ListActors",
            ],
            [f"{core}:memory/{memory_name(stage)}-*"],
        ),
        _allow(
            "SignIn",
            [
                "cognito-idp:DescribeUserPoolClient",
                "cognito-idp:AdminGetUser",
                "cognito-idp:AdminDeleteUser",
                "cognito-idp:AdminDeleteUserAttributes",
                "cognito-idp:AdminLinkProviderForUser",
                "cognito-idp:AdminDisableProviderForUser",
            ],
            [user_pool_arn],
        ),
        _allow(
            "WebHosts",
            ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
            [f"{tables}{web_hosts_table_name(stage)}"],
        ),
        _allow(
            "ToolRules",
            ["dynamodb:GetItem", "dynamodb:PutItem"],
            [f"{tables}{tool_rules_table_name(stage)}"],
        ),
        _allow("Reconnect", ["dynamodb:PutItem"], [f"{tables}{reconnect_table_name(stage)}"]),
    ]


class BackendRole(Construct):
    """Assumed by the stage's IAM user to run the backend locally."""

    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        user_pool_arn: str,
        denies: iam.IManagedPolicy,
    ) -> None:
        super().__init__(scope, cid)
        account = cdk.Aws.ACCOUNT_ID
        policies = [
            iam.ManagedPolicy(
                self,
                part,
                managed_policy_name=f"cordin-{stage.name}-backend-{part.lower()}",
                statements=statements,
            )
            for part, statements in (
                ("Agents", agent_statements(stage)),
                ("Data", data_statements(stage, user_pool_arn=user_pool_arn)),
            )
        ]
        # The hosted functions attach these too (HostingStack).
        self.agent_policy, self.data_policy = policies
        self.role = iam.Role(
            self,
            "Role",
            role_name=backend_role_name(stage),
            description="Cordin backend: only what it needs to run",
            assumed_by=iam.ArnPrincipal(f"arn:aws:iam::{account}:user/{stage.backend_user}"),
            managed_policies=[*policies, denies],
        )
        for policy in policies:
            cdk.Validations.of(policy).acknowledge(
                cdk.Acknowledgment(
                    id="AwsSolutions-IAM5",
                    reason="Wildcards cover Cordin's own resources by name prefix (harnesses, "
                    "agent roles, log groups, connector secrets) or IDs that AWS chooses "
                    "(knowledge bases, gateway and memory suffixes). List and query-result "
                    "calls have no resource-level permissions.",
                )
            )
