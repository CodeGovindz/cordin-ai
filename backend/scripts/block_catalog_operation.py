"""Platform owner's kill switch for catalog connectors (Task 10c, owner's choice 4 a).

The per-user gateway's tokens name the member, not the workspace, so a catalog connector
can only be stopped for every workspace at once. This writes (or removes) one Cedar
`forbid` on the per-user gateway's engine for the current catalog version's operations.
It applies in about 10 s, to every agent version.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/block_catalog_operation.py github getIssue listRepositoryIssues
    uv run python scripts/block_catalog_operation.py github --all
    uv run python scripts/block_catalog_operation.py github --unblock
"""

import argparse
import sys
from typing import Any

import boto3

from cordin.domain.catalog import CATALOG
from cordin.domain.compiler import block_policy_statement
from cordin.domain.connectors import tool_action
from cordin.integrations.agentcore_tools import AgentCoreTools, ToolsConfig

STACK = "cordin-dev-user-tools"


def outputs(session: Any) -> dict[str, str]:
    stack = session.client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("catalog", choices=sorted(CATALOG))
    parser.add_argument("operations", nargs="*")
    parser.add_argument("--all", action="store_true", help="block every operation")
    parser.add_argument("--unblock", action="store_true")
    args = parser.parse_args()
    connector = CATALOG[args.catalog]
    session = boto3.session.Session(region_name="us-east-1")
    out = outputs(session)
    arn = out["UserToolsGatewayArn"]
    tools = AgentCoreTools(
        ToolsConfig(
            stage="dev",
            gateway_id=arn.rsplit("/", 1)[1],
            gateway_arn=arn,
            policy_engine_id=out["UserToolsPolicyEngineId"],
            secret_prefix="unused/",  # noqa: S106 (no secrets are used here)
            provider_prefix="unused-",
        ),
        control=session.client("bedrock-agentcore-control"),
        secrets=None,
    )
    name = f"block_catalog_{connector.id}"
    if args.unblock:
        tools.remove_block(name)
        print(f"{connector.name}: unblocked")
        return
    known = {o.operation_id for o in connector.operations}
    chosen = sorted(known) if args.all else sorted(set(args.operations))
    if not chosen or set(chosen) - known:
        sys.exit(f"name operations of {connector.name} ({', '.join(sorted(known))}) or --all")
    statement = block_policy_statement(
        gateway_arn=arn, actions=[tool_action(connector.target_name, op) for op in chosen]
    )
    tools.put_block(name, statement, f"Platform kill switch for {connector.name}")
    print(f"{connector.name}: blocked {', '.join(chosen)} for every workspace")


if __name__ == "__main__":
    main()
