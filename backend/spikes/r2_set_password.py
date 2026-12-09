"""Run this YOURSELF in your own terminal. It creates (or resets) a browser test user in
the R2 pool (`r2-you@example.com` by default) with a password you type. The password is read with
getpass (not echoed), sent straight to Cognito, and never written anywhere.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2_set_password.py                         # r2-you@example.com
    uv run python spikes/r2_set_password.py r2-user-b@example.com   # a second user

Password rules: at least 14 characters, with upper case, lower case, a digit and a symbol.
"""

import getpass
import sys

from botocore.exceptions import ClientError

from _common import session
from r2_identity import POOL, find_pool

ALLOWED = ("r2-you@example.com", "r2-user-b@example.com")


def main() -> None:
    username = sys.argv[1] if len(sys.argv) > 1 else ALLOWED[0]
    if username not in ALLOWED:
        sys.exit(f"only these spike test users: {', '.join(ALLOWED)}")
    pool_id = find_pool(POOL)
    if pool_id is None:
        sys.exit("R2 pool not found; run setup first")
    first = getpass.getpass(f"New password for {username}: ")
    if first != getpass.getpass("Repeat it: "):
        sys.exit("passwords did not match; nothing changed")
    idp = session().client("cognito-idp")
    try:
        idp.admin_create_user(
            UserPoolId=pool_id,
            Username=username,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": username},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UsernameExistsException":
            raise
    try:
        idp.admin_set_user_password(
            UserPoolId=pool_id, Username=username, Password=first, Permanent=True
        )
    except ClientError as exc:
        # Cognito's message explains which password rule failed; it never echoes the value.
        sys.exit(f"Cognito rejected the password: {exc.response['Error']['Message']}")
    print(f"Done. Sign in as {username} at http://localhost:8000/login")


if __name__ == "__main__":
    main()
