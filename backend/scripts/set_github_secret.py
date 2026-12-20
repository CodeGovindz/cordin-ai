"""Run this YOURSELF in your own terminal after registering the GitHub OAuth App.
It reads the client ID and secret with getpass (not echoed) and stores them in AWS
Secrets Manager as `cordin/dev/github-oauth`. UserToolsStack refers to that secret:
CloudFormation reads the client ID at deploy time, and AgentCore Identity reads the
client secret when it exchanges a GitHub authorization code. Neither value is ever in
the repository, a template, a log or this chat. Running it again replaces the values.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/set_github_secret.py

Cost: one secret, $0.40 a month.
"""

import getpass
import json
import re
import sys

import boto3
from botocore.exceptions import ClientError

SECRET_NAME = "cordin/dev/github-oauth"  # noqa: S105 (the secret's name)
TAGS = [{"Key": "project", "Value": "cordin-ai"}, {"Key": "stage", "Value": "dev"}]


def main() -> None:
    client_id = getpass.getpass("GitHub OAuth App client ID: ").strip()
    client_secret = getpass.getpass("GitHub OAuth App client secret: ").strip()
    if not re.fullmatch(r"(Iv[0-9a-z.]+|Ov[0-9A-Za-z]+|[0-9a-f]{20})", client_id):
        sys.exit("that does not look like a GitHub OAuth App client ID (Ov23li... or 20 hex)")
    if len(client_secret) < 20:
        sys.exit("that does not look like a GitHub client secret")
    value = json.dumps({"client_id": client_id, "client_secret": client_secret})
    sm = boto3.session.Session(region_name="us-east-1").client("secretsmanager")
    try:
        sm.create_secret(
            Name=SECRET_NAME,
            Description="Cordin dev: GitHub OAuth App for the GitHub connector",
            SecretString=value,
            Tags=TAGS,
        )
        print(f"Done. Stored {SECRET_NAME}.")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceExistsException":
            sys.exit(f"Secrets Manager refused: {exc.response['Error']['Code']}")
        sm.put_secret_value(SecretId=SECRET_NAME, SecretString=value)
        print(f"Done. Replaced the value of {SECRET_NAME}.")


if __name__ == "__main__":
    main()
