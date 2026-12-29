"""BackendStack: what the backend's own AWS identity may never do (Task 10d, gate 2).

Anyone holding a harness-accepted bearer token can run root shell commands in their
session (R2a F3). Members and API keys never hold one: the backend keeps every token
server-side. This policy also denies the two command APIs to the backend's own identity,
so neither a backend bug nor a harness switched to IAM sign-in opens that path.

The backend has its own role (backend_role.py, Task 15), which the stage's IAM user
(`StageConfig.backend_user`) assumes to run it locally. The deny is attached to both,
because an explicit deny wins over any allow, including AdministratorAccess. It does not protect
against someone who can edit IAM; it stops code paths, not administrators.

It also denies updating a harness or its runtime. Cordin creates a harness per deployment,
calls it on DEFAULT and never updates it (ADR-0009, amendment), so an update would reach
users unapproved. AgentCore calls `UpdateAgentRuntime` with the caller's permissions when
a harness is updated, and never when one is created.

The policy's `Description` cannot change without replacing the policy, which its fixed
name forbids, so it still mentions only the command APIs.

Costs nothing.
"""

from typing import Any, Final

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

from cordin_infra.backend_role import BackendRole
from cordin_infra.config import StageConfig

# The AgentCore Runtime command APIs (InvokeAgentRuntimeCommand runs a command;
# ...CommandShell opens an interactive shell). R2a experiment 13 simulated this deny.
COMMAND_ACTIONS: Final = (
    "bedrock-agentcore:InvokeAgentRuntimeCommand",
    "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
)
# Changing what a published harness serves (ADR-0009, amendment).
UPDATE_ACTIONS: Final = (
    "bedrock-agentcore:UpdateHarness",
    "bedrock-agentcore:UpdateAgentRuntime",
)


class BackendStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        user_pool_arn: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        users = (
            [iam.User.from_user_name(self, "BackendUser", stage.backend_user)]
            if stage.backend_user
            else []
        )
        self.denies = iam.ManagedPolicy(
            self,
            "BackendDenies",
            managed_policy_name=f"cordin-{stage.name}-backend-denies",
            description="Cordin backend: never the AgentCore Runtime command APIs",
            statements=[
                iam.PolicyStatement(
                    sid="NeverRuntimeCommands",
                    effect=iam.Effect.DENY,
                    actions=list(COMMAND_ACTIONS),
                    resources=["*"],
                ),
                iam.PolicyStatement(
                    sid="NeverUpdateHarness",
                    effect=iam.Effect.DENY,
                    actions=list(UPDATE_ACTIONS),
                    resources=["*"],
                ),
            ],
            users=users,
        )
        cdk.CfnOutput(self, "BackendDeniesArn", value=self.denies.managed_policy_arn)
        self.backend: BackendRole | None = None
        if stage.backend_user and user_pool_arn:
            backend = BackendRole(
                self, "Backend", stage=stage, user_pool_arn=user_pool_arn, denies=self.denies
            )
            cdk.CfnOutput(self, "BackendRoleArn", value=backend.role.role_arn)
            self.backend = backend
