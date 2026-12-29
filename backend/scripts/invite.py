"""Who may create a Cordin account (ADR-0017). Run it yourself; emails stay on your side.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/invite.py add you@example.com
    uv run python scripts/invite.py list
    uv run python scripts/invite.py remove them@example.com

The list is read by the pre sign-up trigger. Taking an email off it does not shut anyone
out (Task 15b F130), so `remove` also disables their account, signs them out and revokes
the API keys they made in the hosted app. A signed-in browser loses access within 15
minutes, when its token next needs refreshing.
"""

import argparse
import sys
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from botocore.exceptions import ClientError

from cordin.repositories.api_keys import ApiKeyRepository
from cordin.repositories.workspaces import WorkspaceRepository

REGION: Final = "us-east-1"
PARAMETER: Final = "/cordin/dev/signup-allowlist"
AUTH_STACK: Final = "cordin-dev-auth"
TABLE: Final = "cordin-dev-app"  # the hosted app's table
TAGS: Final = [{"Key": "project", "Value": "cordin-ai"}, {"Key": "stage", "Value": "dev"}]
EMAIL_ATTRIBUTES: Final = ("email", "custom:google_email")


def session() -> boto3.session.Session:
    return boto3.session.Session(region_name=REGION)


def read_list() -> list[str]:
    try:
        value = session().client("ssm").get_parameter(Name=PARAMETER, WithDecryption=True)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ParameterNotFound":
            return []
        raise
    return [line for line in value["Parameter"]["Value"].splitlines() if line]


def write_list(emails: list[str]) -> None:
    ssm = session().client("ssm")
    # A parameter cannot be empty: a lone newline reads back as no one.
    value = "\n".join(sorted(set(emails))) or "\n"
    ssm.put_parameter(Name=PARAMETER, Value=value, Type="SecureString", Overwrite=True)
    ssm.add_tags_to_resource(ResourceType="Parameter", ResourceId=PARAMETER, Tags=TAGS)


def pool_id() -> str:
    stack = session().client("cloudformation").describe_stacks(StackName=AUTH_STACK)["Stacks"][0]
    return str(next(o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "UserPoolId"))


def accounts(pool: str, email: str) -> list[dict[str, Any]]:
    """Every account with this address, password or Google. Cognito cannot filter on the
    Google attribute, so all accounts are read."""
    found = []
    for page in (
        session().client("cognito-idp").get_paginator("list_users").paginate(UserPoolId=pool)
    ):
        for user in page["Users"]:
            attributes = {a["Name"]: a["Value"] for a in user["Attributes"]}
            if any(attributes.get(name, "").lower() == email for name in EMAIL_ATTRIBUTES):
                found.append({"username": user["Username"], "sub": attributes["sub"]})
    return found


def revoke_keys(sub: str) -> int:
    dynamodb = session().client("dynamodb")
    workspaces = WorkspaceRepository(dynamodb, TABLE)
    keys = ApiKeyRepository(dynamodb, TABLE, clock=lambda: datetime.now(UTC))
    revoked = 0
    try:
        for membership in workspaces.for_user(sub):
            for key in keys.list(membership.workspace_id):
                if key.created_by == sub and key.revoked_at is None:
                    keys.revoke(membership.workspace_id, key.id, actor="owner:invite-script")
                    revoked += 1
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        print("The hosted app's table does not exist yet: no API keys to revoke.")
    return revoked


def add(email: str) -> None:
    write_list([*read_list(), email])
    print("Invited.")
    cognito, pool = session().client("cognito-idp"), pool_id()
    for user in accounts(pool, email):
        cognito.admin_enable_user(UserPoolId=pool, Username=user["username"])
        print("Their existing account is enabled.")


def remove(email: str) -> None:
    write_list([e for e in read_list() if e != email])
    print("Off the invite list.")
    cognito, pool = session().client("cognito-idp"), pool_id()
    found = accounts(pool, email)
    for user in found:
        cognito.admin_disable_user(UserPoolId=pool, Username=user["username"])
        cognito.admin_user_global_sign_out(UserPoolId=pool, Username=user["username"])
        revoked = revoke_keys(user["sub"])
        print(f"Account disabled and signed out; {revoked} API key(s) revoked.")
    if not found:
        print("No account has this address.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("add").add_argument("email")
    sub.add_parser("remove").add_argument("email")
    sub.add_parser("list")
    args = parser.parse_args()
    if args.cmd == "list":
        emails = read_list()
        print("\n".join(emails) if emails else "No one is invited.")
        return
    email = args.email.strip().lower()
    if email.count("@") != 1 or any(c.isspace() for c in email):
        sys.exit("that is not an email address")
    (add if args.cmd == "add" else remove)(email)


if __name__ == "__main__":
    main()
