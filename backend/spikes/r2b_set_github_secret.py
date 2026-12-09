"""Run this YOURSELF in your own terminal after creating the GitHub OAuth App.
It reads the app's client ID and secret with getpass (not echoed) and sends them straight
to AgentCore Identity, which stores the secret in AWS Secrets Manager. Nothing is printed
or written to disk.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2b_set_github_secret.py
"""

import getpass
import sys

from botocore.exceptions import ClientError

from _common import session
from r2b_consent import GITHUB_PROVIDER

client_id = getpass.getpass("GitHub OAuth App Client ID: ").strip()
client_secret = getpass.getpass("GitHub OAuth App Client secret: ").strip()
if not client_id or not client_secret:
    sys.exit("both values are required; nothing changed")
try:
    session().client("bedrock-agentcore-control").update_oauth2_credential_provider(
        name=GITHUB_PROVIDER,
        credentialProviderVendor="GithubOauth2",
        oauth2ProviderConfigInput={
            "githubOauth2ProviderConfig": {"clientId": client_id, "clientSecret": client_secret}
        },
    )
except ClientError as exc:
    sys.exit(f"AgentCore rejected the update: {exc.response['Error']['Code']}")
print("Done. The GitHub credentials are stored in AgentCore Identity.")
