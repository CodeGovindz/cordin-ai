"""Who asked to be invited. Run it yourself; emails stay on your side.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/waitlist.py list
    uv run python scripts/waitlist.py remove them@example.com

To invite someone, use `scripts/invite.py add`.
"""

import argparse
from typing import Final

import boto3

from cordin.repositories.waitlist import WaitlistRepository

REGION: Final = "us-east-1"
TABLE: Final = "cordin-dev-app"  # the hosted app's table


def main() -> None:
    parser = argparse.ArgumentParser(description="The waitlist")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("remove").add_argument("email")
    args = parser.parse_args()
    client = boto3.session.Session(region_name=REGION).client("dynamodb")
    waitlist = WaitlistRepository(client, TABLE)
    if args.cmd == "remove":
        removed = waitlist.remove(args.email.strip().lower())
        print("Removed." if removed else "That address is not on the list.")
        return
    entries = waitlist.list()
    for e in entries:
        print(f"{e.joined_at:%Y-%m-%d}  {e.email}  {e.name}  {e.use}".rstrip())
    print(f"{len(entries)} on the list.")


if __name__ == "__main__":
    main()
