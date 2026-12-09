"""Run this YOURSELF in your own terminal after creating the Google OAuth client.
It reads the client ID and secret with getpass (not echoed) and sends them straight to
Cognito, which stores them in the user pool's `Google` identity provider. Nothing is
printed or written to disk. Running it again replaces the stored values.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2c_set_google.py
"""

import getpass
import sys

from botocore.exceptions import ClientError

from _common import session
from r2_identity import POOL, find_pool

PROVIDER = "Google"
# Google's `sub` becomes the Cognito username (`Google_<sub>`); email is copied to the
# profile so the sign-in shows who it is.
ATTRIBUTES = {"username": "sub", "email": "email", "email_verified": "email_verified"}

pool_id = find_pool(POOL)
if pool_id is None:
    sys.exit("R2 pool not found")
client_id = getpass.getpass("Google OAuth client ID: ").strip()
client_secret = getpass.getpass("Google OAuth client secret: ").strip()
if not client_id or not client_secret:
    sys.exit("both values are required; nothing changed")
details = {
    "client_id": client_id,
    "client_secret": client_secret,
    "authorize_scopes": "openid email profile",
}
idp = session().client("cognito-idp")
try:
    try:
        idp.create_identity_provider(
            UserPoolId=pool_id,
            ProviderName=PROVIDER,
            ProviderType="Google",
            ProviderDetails=details,
            AttributeMapping=ATTRIBUTES,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "DuplicateProviderException":
            raise
        idp.update_identity_provider(
            UserPoolId=pool_id,
            ProviderName=PROVIDER,
            ProviderDetails=details,
            AttributeMapping=ATTRIBUTES,
        )
except ClientError as exc:
    # Cognito's message names the problem; it never echoes the secret.
    sys.exit(
        f"Cognito rejected it: {exc.response['Error']['Code']}: {exc.response['Error']['Message']}"
    )
print("Done. Google is configured in the R2 user pool.")
