"""CDK app entry point. `npx cdk synth` and `npx cdk deploy` run this from infra/.

Stacks are region-pinned and account-agnostic at synth time: the account comes from the
deploying credentials (CDK_DEFAULT_ACCOUNT), so it never appears in this repository.
"""

import os
from pathlib import Path

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from cordin_infra.agents_stack import AgentsStack
from cordin_infra.auth_stack import AuthStack
from cordin_infra.backend_stack import BackendStack
from cordin_infra.certificate_stack import CertificateStack
from cordin_infra.config import PROJECT_TAG, REGION, STAGES
from cordin_infra.hosting_stack import HostingStack
from cordin_infra.memory_stack import MemoryStack
from cordin_infra.tool_filter_stack import ToolFilterStack
from cordin_infra.tool_hook_stack import ToolHookStack
from cordin_infra.tools_stack import ToolsStack
from cordin_infra.user_tools_stack import UserToolsStack
from cordin_infra.web_fetch_stack import WebFetchStack
from cordin_infra.web_stack import WebStack

# Built by `backend/scripts/build_lambda.py` before `cdk synth`, `diff` or `deploy`.
LAMBDA_PACKAGE = Path(__file__).resolve().parents[1] / "backend" / "dist" / "lambda.zip"
# Built by `npm run build` in web/.
WEB_SITE = Path(__file__).resolve().parents[1] / "web" / "dist"


def build_app(context: dict[str, str] | None = None) -> cdk.App:
    app = cdk.App(context=context)
    stage = STAGES[str(app.node.try_get_context("stage") or "dev")]
    env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    auth = AuthStack(app, f"cordin-{stage.name}-auth", stage=stage, env=env)
    agents = AgentsStack(app, f"cordin-{stage.name}-agents", stage=stage, env=env)
    backend = BackendStack(
        app,
        f"cordin-{stage.name}-backend",
        stage=stage,
        user_pool_arn=auth.user_pool.user_pool_arn,
        env=env,
    )
    memory = MemoryStack(app, f"cordin-{stage.name}-memory", stage=stage, env=env)
    tool_filter = ToolFilterStack(app, f"cordin-{stage.name}-tool-filter", stage=stage, env=env)
    tool_hook = ToolHookStack(app, f"cordin-{stage.name}-tool-hook", stage=stage, env=env)
    web_fetch = WebFetchStack(app, f"cordin-{stage.name}-web-fetch", stage=stage, env=env)
    tools = ToolsStack(
        app,
        f"cordin-{stage.name}-tools",
        stage=stage,
        tool_filter=tool_filter.function,
        web_fetch=web_fetch.function,
        env=env,
    )
    user_tools = UserToolsStack(
        app,
        f"cordin-{stage.name}-user-tools",
        stage=stage,
        auth=auth,
        tool_filter=tool_filter.function,
        env=env,
    )
    if stage.public_host is not None:
        certificate = CertificateStack(
            app, f"cordin-{stage.name}-certificate", stage=stage, env=env
        )
        package = app.node.try_get_context("lambda_package")
        HostingStack(
            app,
            f"cordin-{stage.name}-app",
            stage=stage,
            auth=auth,
            agents=agents,
            backend=backend,
            tools=tools,
            user_tools=user_tools,
            tool_filter=tool_filter,
            tool_hook=tool_hook,
            web_fetch=web_fetch,
            memory=memory,
            certificate=certificate.certificate,
            package=Path(str(package)) if package else LAMBDA_PACKAGE,
            env=env,
        )

    if stage.app_host is not None and stage.public_host is not None:
        app_certificate = CertificateStack(
            app,
            f"cordin-{stage.name}-web-certificate",
            stage=stage,
            host=stage.app_host,
            env=env,
        )
        site = app.node.try_get_context("web_site")
        WebStack(
            app,
            f"cordin-{stage.name}-web",
            stage=stage,
            certificate=app_certificate.certificate,
            site=Path(str(site)) if site else WEB_SITE,
            env=env,
        )

    cdk.Tags.of(app).add("project", PROJECT_TAG)
    cdk.Tags.of(app).add("stage", stage.name)
    # Security rule checks; an unsuppressed finding fails synthesis.
    cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app, verbose=True))
    return app


if __name__ == "__main__":
    build_app().synth()
