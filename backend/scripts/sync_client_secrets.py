"""Copy the Cognito client secrets of the token-exchange and Consent Portal clients into
the Secrets Manager secrets that AgentCore Identity reads (UserToolsStack).

Cognito generates these secrets; CloudFormation cannot pass them on without storing them
in a template or a custom resource's output. This script reads each one from Cognito and
writes it to its secret, in this process only: nothing is printed or logged. Run it after
the first deploy of `cordin-<stage>-user-tools`, and again if a client is replaced.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/sync_client_secrets.py
"""

import json
import sys

import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
AUTH_STACK = "cordin-dev-auth"
USER_TOOLS_STACK = "cordin-dev-user-tools"
CLIENTS = {
    "ExchangeClientId": "cordin/dev/cognito/exchange",
    "PortalClientId": "cordin/dev/cognito/portal",
}
JSON_KEY = "client_secret"


def main() -> None:
    session = boto3.session.Session(region_name=REGION)
    cfn, idp = session.client("cloudformation"), session.client("cognito-idp")
    sm = session.client("secretsmanager")
    try:
        stack = cfn.describe_stacks(StackName=AUTH_STACK)["Stacks"][0]
    except ClientError as exc:
        sys.exit(f"cannot read {AUTH_STACK}: {exc.response['Error']['Code']}")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    pool = outputs["UserPoolId"]
    for output, secret_name in CLIENTS.items():
        client_id = outputs.get(output)
        if client_id is None:
            sys.exit(f"{AUTH_STACK} has no output {output}; deploy it first")
        secret = idp.describe_user_pool_client(UserPoolId=pool, ClientId=client_id)[
            "UserPoolClient"
        ]["ClientSecret"]
        current = sm.get_secret_value(SecretId=secret_name)["SecretString"]
        if json.loads(current).get(JSON_KEY) == secret:
            print(f"{secret_name}: already in sync")
            continue
        sm.put_secret_value(SecretId=secret_name, SecretString=json.dumps({JSON_KEY: secret}))
        print(f"{secret_name}: updated")
    check_portal_callback(session, pool, outputs["PortalClientId"])


def check_portal_callback(session: boto3.session.Session, pool: str, client_id: str) -> None:
    """The portal client's callback is built from the gateway ID in the stage config
    (Task 10b F45); it must match the URL the live portal reports."""
    try:
        stack = session.client("cloudformation").describe_stacks(StackName=USER_TOOLS_STACK)
    except ClientError:
        print(f"{USER_TOOLS_STACK} not deployed yet; callback not checked")
        return
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Stacks"][0].get("Outputs", [])}
    expected = f"{outputs['ConsentPortalUrl'].rstrip('/')}/callback"
    client = session.client("cognito-idp").describe_user_pool_client(
        UserPoolId=pool, ClientId=client_id
    )["UserPoolClient"]
    if client.get("CallbackURLs") != [expected]:
        sys.exit(
            f"the portal client's callback is not {expected}: set user_tools_gateway_id in "
            "infra/cordin_infra/config.py and deploy cordin-dev-auth"
        )
    print("portal callback matches the live portal")


if __name__ == "__main__":
    main()
