"""Print PowerShell lines that point the local backend at the deployed AuthStack.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/auth_env.py | Invoke-Expression

The values are identifiers, not secrets. The app client's secret is read from Cognito
by the backend itself at startup.
"""

import sys

import boto3
from botocore.exceptions import ClientError

STACK = "cordin-dev-auth"
OUTPUTS = {
    "UserPoolId": "CORDIN_AUTH_USER_POOL_ID",
    "BffClientId": "CORDIN_AUTH_CLIENT_ID",
    "AuthBaseUrl": "CORDIN_AUTH_DOMAIN_URL",
}


def main() -> None:
    cfn = boto3.session.Session(region_name="us-east-1").client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=STACK)["Stacks"][0]
    except ClientError as exc:
        sys.exit(f"cannot read stack {STACK}: {exc.response['Error']['Code']}")
    values = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    for key, env in OUTPUTS.items():
        if key not in values:
            sys.exit(f"stack output {key} missing")
        print(f"$env:{env} = '{values[key]}'")
    google = "true" if values.get("GoogleSignIn") == "enabled" else "false"
    print(f"$env:CORDIN_AUTH_GOOGLE_ENABLED = '{google}'")


if __name__ == "__main__":
    main()
