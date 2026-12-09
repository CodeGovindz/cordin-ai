"""R2c spike: Google sign-in through Cognito, and linking it to an existing account.

    $env:AWS_PROFILE = "cordin-dev"
    #  -> owner creates the Google OAuth client, then runs spikes/r2c_set_google.py
    uv run python spikes/r2c_federation.py enable    # Google on the BFF + portal clients
    #  -> owner signs in with Google (G1: not linked, a separate user)
    uv run python spikes/r2c_federation.py status
    uv run python spikes/r2c_federation.py link      # G2: link Google to r2-you
    #  -> owner signs in with Google again (should now be r2-you)
    uv run python spikes/r2c_federation.py unlink    # G3: undo the link
    uv run python spikes/r2c_federation.py teardown  # Google provider and Google users

Cognito only links a Google identity that has not signed in yet (AdminLinkProviderForUser
docs). After G1 the Google profile exists, so `link` deletes it first, as the Cognito
guide says. That profile holds nothing but what Google sent at sign-in.

The Google account's own ID and email are personal data: records keep a short hash of
the ID and never the email.
"""

import argparse
import hashlib
import json
import sys
from typing import Any

from botocore.exceptions import ClientError

from _common import single_instance_lock
from r2_identity import BFF_CLIENT, RESULTS, find_client, idp, record
from r2b_consent import CONSENT_CLIENT, require_pool
from r2b_obo import update_client

PROVIDER = "Google"
NATIVE_USER = "r2-you@example.com"
CLIENTS = (BFF_CLIENT, CONSENT_CLIENT)


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def google_users(pool_id: str) -> list[dict[str, Any]]:
    users = []
    for page in idp().get_paginator("list_users").paginate(UserPoolId=pool_id):
        users += [u for u in page["Users"] if u["Username"].startswith(f"{PROVIDER}_")]
    return users


def attrs(user: dict[str, Any]) -> dict[str, str]:
    raw = user.get("Attributes") or user.get("UserAttributes") or []
    return {a["Name"]: a["Value"] for a in raw}


def native(pool_id: str) -> dict[str, Any]:
    """The local profile: by its original email, or, once a linked Google sign-in has
    replaced that email (R2c finding), as the non-`Google_` user with a Google link."""
    try:
        return dict(idp().admin_get_user(UserPoolId=pool_id, Username=NATIVE_USER))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UserNotFoundException":
            raise
    for page in idp().get_paginator("list_users").paginate(UserPoolId=pool_id):
        for u in page["Users"]:
            linked = [i.get("providerName") for i in _identities(attrs(u).get("identities"))]
            if not u["Username"].startswith(f"{PROVIDER}_") and PROVIDER in linked:
                return dict(u)
    # After `unlink` the profile has neither: use the sub recorded by `link`.
    linked_subs = [
        json.loads(line).get("native_sub")
        for line in (RESULTS / "measurements.jsonl").read_text(encoding="utf-8").splitlines()
        if '"google_linked"' in line
    ]
    if linked_subs:
        found = idp().list_users(UserPoolId=pool_id, Filter=f'sub = "{linked_subs[-1]}"')
        if found["Users"]:
            return dict(found["Users"][0])
    sys.exit(f"{NATIVE_USER} not found by email, Google link or recorded sub")


def set_providers(pool_id: str, *, with_google: bool) -> None:
    for name in CLIENTS:
        client = find_client(pool_id, name)
        if client is None:
            continue
        current = set(client.get("SupportedIdentityProviders", []))
        wanted = current | {PROVIDER} if with_google else current - {PROVIDER}
        update_client(pool_id, client["ClientId"], SupportedIdentityProviders=sorted(wanted))


# ----------------------------------------------------------------- commands


def cmd_enable(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    try:
        idp().describe_identity_provider(UserPoolId=pool_id, ProviderName=PROVIDER)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            sys.exit("Google provider missing: the owner runs spikes/r2c_set_google.py first")
        raise
    set_providers(pool_id, with_google=True)
    record("google_enabled", clients=list(CLIENTS))


def cmd_status(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    you = native(pool_id)
    you_attrs = attrs(you)
    record(
        "federation_status",
        google_profiles=[
            {
                "google_id_hash": short_hash(u["Username"].removeprefix(f"{PROVIDER}_")),
                "status": u["UserStatus"],
                "sub": attrs(u).get("sub"),
                "has_email": "email" in attrs(u),
            }
            for u in google_users(pool_id)
        ],
        native_user={
            "sub": you_attrs.get("sub"),
            "linked_providers": [
                i.get("providerName") for i in _identities(you_attrs.get("identities"))
            ],
            # A linked sign-in copies Google's mapped attributes onto this profile.
            "email_still_example_com": you_attrs.get("email") == NATIVE_USER,
            "email_verified": you_attrs.get("email_verified"),
            "status": you.get("UserStatus"),
        },
    )


def _identities(raw: str | None) -> list[dict[str, Any]]:
    return list(json.loads(raw)) if raw else []


def cmd_link(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    profiles = google_users(pool_id)
    if len(profiles) != 1:
        sys.exit(f"expected exactly one Google profile from the G1 sign-in, found {len(profiles)}")
    google_id = profiles[0]["Username"].removeprefix(f"{PROVIDER}_")
    you = native(pool_id)
    idp().admin_delete_user(UserPoolId=pool_id, Username=profiles[0]["Username"])
    record("google_profile_deleted", google_id_hash=short_hash(google_id))
    idp().admin_link_provider_for_user(
        UserPoolId=pool_id,
        DestinationUser={"ProviderName": "Cognito", "ProviderAttributeValue": you["Username"]},
        SourceUser={
            "ProviderName": PROVIDER,
            "ProviderAttributeName": "Cognito_Subject",
            "ProviderAttributeValue": google_id,
        },
    )
    record(
        "google_linked",
        google_id_hash=short_hash(google_id),
        native_sub=attrs(you).get("sub"),
    )


def cmd_unlink(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    you = attrs(native(pool_id))
    for ident in _identities(you.get("identities")):
        if ident.get("providerName") != PROVIDER:
            continue
        idp().admin_disable_provider_for_user(
            UserPoolId=pool_id,
            User={
                "ProviderName": PROVIDER,
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": ident["userId"],
            },
        )
        record("google_unlinked", google_id_hash=short_hash(ident["userId"]))


def cmd_teardown(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    cmd_unlink(_)
    for u in google_users(pool_id):
        idp().admin_delete_user(UserPoolId=pool_id, Username=u["Username"])
        record(
            "google_profile_deleted",
            google_id_hash=short_hash(u["Username"].removeprefix(f"{PROVIDER}_")),
        )
    set_providers(pool_id, with_google=False)
    try:
        idp().delete_identity_provider(UserPoolId=pool_id, ProviderName=PROVIDER)
        record("google_provider_deleted")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (
        ("enable", cmd_enable),
        ("status", cmd_status),
        ("link", cmd_link),
        ("unlink", cmd_unlink),
        ("teardown", cmd_teardown),
    ):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
