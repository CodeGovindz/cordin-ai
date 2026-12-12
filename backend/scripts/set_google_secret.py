"""Run this YOURSELF in your own terminal after creating the Google OAuth client.

It reads the client ID and secret with getpass (not echoed) and stores them in AWS
Secrets Manager as `cordin/dev/google-oauth`. AuthStack refers to that secret, and
CloudFormation reads it at deploy time, so neither value is ever in the repository, a
template, a log or this chat. Running it again replaces the stored values.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/set_google_secret.py

Cost: one secret, $0.40 a month.
"""

import getpass
import json
import sys

import boto3
from botocore.exceptions import ClientError

SECRET_NAME = "cordin/dev/google-oauth"  # noqa: S105 (the secret's name)
TAGS = [{"Key": "project", "Value": "cordin-ai"}, {"Key": "stage", "Value": "dev"}]


def main() -> None:
    client_id = getpass.getpass("Google OAuth client ID: ").strip()
    client_secret = getpass.getpass("Google OAuth client secret: ").strip()
    if not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
        sys.exit("expected a client ID ending in .apps.googleusercontent.com and a secret")
    value = json.dumps({"client_id": client_id, "client_secret": client_secret})
    sm = boto3.session.Session(region_name="us-east-1").client("secretsmanager")
    try:
        sm.create_secret(
            Name=SECRET_NAME,
            Description="Cordin dev: Google OAuth client for Cognito sign-in",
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
