"""Print PowerShell lines that point the local backend at the deployed stacks.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/auth_env.py | Invoke-Expression
    uv run python scripts/auth_env.py --agentcore | Invoke-Expression   # publishing, tools

The values are identifiers, not secrets. App client secrets are read from Cognito by
the backend itself at startup.
"""

import argparse
import sys

import boto3
from botocore.exceptions import ClientError

AUTH_STACK = "cordin-dev-auth"
AGENTS_STACK = "cordin-dev-agents"
AUTH_OUTPUTS = {
    "UserPoolId": "CORDIN_AUTH_USER_POOL_ID",
    "BffClientId": "CORDIN_AUTH_CLIENT_ID",
    "AuthBaseUrl": "CORDIN_AUTH_DOMAIN_URL",
    "InvokerClientId": "CORDIN_AUTH_INVOKER_CLIENT_ID",
}
AGENTS_OUTPUTS = {
    "AgentBoundaryArn": "CORDIN_AGENT_BOUNDARY_ARN",
    "AgentRolePath": "CORDIN_AGENT_ROLE_PATH",
    "HarnessNamePrefix": "CORDIN_HARNESS_NAME_PREFIX",
}
TOOLS_STACK = "cordin-dev-tools"
TOOLS_OUTPUTS = {
    "ToolsGatewayArn": "CORDIN_TOOLS_GATEWAY_ARN",
    "ToolsPolicyEngineId": "CORDIN_TOOLS_POLICY_ENGINE_ID",
    "ConnectorSecretPrefix": "CORDIN_CONNECTOR_SECRET_PREFIX",
    "CredentialProviderPrefix": "CORDIN_CREDENTIAL_PROVIDER_PREFIX",
}
TOOL_FILTER_STACK = "cordin-dev-tool-filter"
TOOL_HOOK_STACK = "cordin-dev-tool-hook"
WEB_FETCH_STACK = "cordin-dev-web-fetch"
MEMORY_STACK = "cordin-dev-memory"
USER_TOOLS_STACK = "cordin-dev-user-tools"
USER_TOOLS_OUTPUTS = {
    "UserToolsGatewayArn": "CORDIN_USER_TOOLS_GATEWAY_ARN",
    "ExchangeProviderArn": "CORDIN_EXCHANGE_PROVIDER_ARN",
    "ExchangeSecretArn": "CORDIN_EXCHANGE_SECRET_ARN",
    "ConsentPortalUrl": "CORDIN_CONSENT_PORTAL_URL",
}


def outputs(name: str) -> dict[str, str]:
    cfn = boto3.session.Session(region_name="us-east-1").client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as exc:
        sys.exit(f"cannot read stack {name}: {exc.response['Error']['Code']}")
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def optional_outputs(name: str) -> dict[str, str]:
    """Outputs of a stack that may not be deployed yet: empty if it is not."""
    cfn = boto3.session.Session(region_name="us-east-1").client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError:
        return {}
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def emit(values: dict[str, str], wanted: dict[str, str]) -> None:
    for key, env in wanted.items():
        if key not in values:
            sys.exit(f"stack output {key} missing")
        print(f"$env:{env} = '{values[key]}'")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agentcore", action="store_true", help="publish to AgentCore")
    args = parser.parse_args()
    auth = outputs(AUTH_STACK)
    emit(auth, AUTH_OUTPUTS)
    google = "true" if auth.get("GoogleSignIn") == "enabled" else "false"
    print(f"$env:CORDIN_AUTH_GOOGLE_ENABLED = '{google}'")
    if args.agentcore:
        emit(outputs(AGENTS_STACK), AGENTS_OUTPUTS)
        print("$env:CORDIN_PUBLISH_TARGET = 'agentcore'")
        # Connectors (Task 10) need the tool gateway; without it they are unavailable.
        tools = outputs(TOOLS_STACK)
        emit(tools, TOOLS_OUTPUTS)
        # Knowledge connectors (Task 12), once the stack has their role.
        if "KnowledgeRoleArn" in tools:
            print(f"$env:CORDIN_KNOWLEDGE_ROLE_ARN = '{tools['KnowledgeRoleArn']}'")
        # Catalog connectors (Task 10b); GitHub only once its OAuth App is configured.
        user_tools = outputs(USER_TOOLS_STACK)
        emit(user_tools, USER_TOOLS_OUTPUTS)
        if "GithubProviderArn" in user_tools:
            print(f"$env:CORDIN_GITHUB_PROVIDER_ARN = '{user_tools['GithubProviderArn']}'")
        # Reconnect requests for catalog connectors (Task 10c2).
        tool_filter = outputs(TOOL_FILTER_STACK)
        if "ReconnectTableName" in tool_filter:
            print(f"$env:CORDIN_RECONNECT_TABLE = '{tool_filter['ReconnectTableName']}'")
        # Built-in tools (Task 11): the hook and its rules table.
        # Web connectors (Task 11b): the fetch function and its host table.
        web = optional_outputs(WEB_FETCH_STACK)
        if "WebFetchArn" in web and "WebHostsTableName" in web:
            print(f"$env:CORDIN_WEB_FETCH_ARN = '{web['WebFetchArn']}'")
            print(f"$env:CORDIN_WEB_HOSTS_TABLE = '{web['WebHostsTableName']}'")
        # Long-term memory (Task 13).
        memory = optional_outputs(MEMORY_STACK)
        if "MemoryId" in memory:
            print(f"$env:CORDIN_MEMORY_ID = '{memory['MemoryId']}'")
        hook = optional_outputs(TOOL_HOOK_STACK)
        if "ToolHookArn" in hook and "ToolRulesTableName" in hook:
            print(f"$env:CORDIN_TOOL_HOOK_ARN = '{hook['ToolHookArn']}'")
            print(f"$env:CORDIN_TOOL_RULES_TABLE = '{hook['ToolRulesTableName']}'")


if __name__ == "__main__":
    main()
