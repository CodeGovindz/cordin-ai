"""CDK app entry point. `npx cdk synth` and `npx cdk deploy` run this from infra/.

Stacks are region-pinned and account-agnostic at synth time: the account comes from the
deploying credentials (CDK_DEFAULT_ACCOUNT), so it never appears in this repository.
"""

import os

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from cordin_infra.agents_stack import AgentsStack
from cordin_infra.auth_stack import AuthStack
from cordin_infra.backend_stack import BackendStack
from cordin_infra.config import PROJECT_TAG, REGION, STAGES
from cordin_infra.memory_stack import MemoryStack
from cordin_infra.tool_filter_stack import ToolFilterStack
from cordin_infra.tool_hook_stack import ToolHookStack
from cordin_infra.tools_stack import ToolsStack
from cordin_infra.user_tools_stack import UserToolsStack
from cordin_infra.web_fetch_stack import WebFetchStack


def build_app() -> cdk.App:
    app = cdk.App()
    stage = STAGES[str(app.node.try_get_context("stage") or "dev")]
    env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    auth = AuthStack(app, f"cordin-{stage.name}-auth", stage=stage, env=env)
    AgentsStack(app, f"cordin-{stage.name}-agents", stage=stage, env=env)
    BackendStack(
        app,
        f"cordin-{stage.name}-backend",
        stage=stage,
        user_pool_arn=auth.user_pool.user_pool_arn,
        env=env,
    )
    MemoryStack(app, f"cordin-{stage.name}-memory", stage=stage, env=env)
    tool_filter = ToolFilterStack(app, f"cordin-{stage.name}-tool-filter", stage=stage, env=env)
    ToolHookStack(app, f"cordin-{stage.name}-tool-hook", stage=stage, env=env)
    web_fetch = WebFetchStack(app, f"cordin-{stage.name}-web-fetch", stage=stage, env=env)
    ToolsStack(
        app,
        f"cordin-{stage.name}-tools",
        stage=stage,
        tool_filter=tool_filter.function,
        web_fetch=web_fetch.function,
        env=env,
    )
    UserToolsStack(
        app,
        f"cordin-{stage.name}-user-tools",
        stage=stage,
        auth=auth,
        tool_filter=tool_filter.function,
        env=env,
    )
    cdk.Tags.of(app).add("project", PROJECT_TAG)
    cdk.Tags.of(app).add("stage", stage.name)
    # Security rule checks; an unsuppressed finding fails synthesis.
    cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app, verbose=True))
    return app


if __name__ == "__main__":
    build_app().synth()
