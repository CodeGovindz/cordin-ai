"""Live check of the refresh-token behaviour Task 5 depends on, with a real sign-in.

Cognito's sign-in page cannot be scripted, so the owner signs in once in a browser
against the locally running backend. This script then takes that newest session from
DynamoDB Local, ENDS it, and uses its refresh token to check, against real Cognito:

1. REFRESH_TOKEN_AUTH (user-pool API) is refused for this client.
2. A token-endpoint refresh returns a NEW refresh token (rotation on).
3. After the 30 s grace period the old refresh token is refused.
4. Revoking the new refresh token makes it unusable, and also revokes the access
   token issued from it (GetUser fails). This closes R2a F7.

Only outcomes are printed and recorded; no token is printed.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python scripts/auth_env.py | Invoke-Expression
    $env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
    uv run python scripts/live_session_probe.py
"""

import base64
import hashlib
import hmac
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import httpx2
from botocore.exceptions import ClientError

from cordin.core.config import Settings
from cordin.integrations.cognito import load_client_secret
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.repositories.sessions import SessionRepository

GRACE_SECONDS = 30
RESULTS = Path(__file__).resolve().parents[2] / "docs" / "research" / "task-05"


def record(kind: str, **fields: Any) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"at": datetime.now(UTC).isoformat(), "kind": kind, **fields})
    with (RESULTS / "live-session-probe.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    print(line, flush=True)


def newest_session(settings: Settings) -> tuple[str, str, str]:
    client = create_dynamodb_client(settings)
    items = client.scan(
        TableName=settings.dynamodb_table,
        FilterExpression="SK = :s",
        ExpressionAttributeValues={":s": {"S": "SESSION"}},
    )["Items"]  # local dev table only; the product never scans
    if not items:
        sys.exit("no session in DynamoDB Local: sign in in the browser first")
    item = max(items, key=lambda i: i["created_at"]["S"])
    return (
        item["PK"]["S"].removeprefix("SESSION#"),
        item["refresh_token"]["S"],
        item["user_sub"]["S"],
    )


def main() -> None:
    settings = Settings()
    if not (settings.auth_enabled and settings.dynamodb_endpoint_url):
        sys.exit("set the CORDIN_AUTH_* variables and CORDIN_DYNAMODB_ENDPOINT_URL first")
    pool, client_id, domain = (
        settings.auth_user_pool_id,
        settings.auth_client_id,
        settings.auth_domain_url,
    )
    if pool is None or client_id is None or domain is None:
        sys.exit("auth settings incomplete")
    idp = boto3.session.Session(region_name=settings.aws_region).client("cognito-idp")
    secret = load_client_secret(idp, pool, client_id)
    auth = httpx2.BasicAuth(client_id, secret)

    session_hash, original, user_sub = newest_session(settings)
    SessionRepository(create_dynamodb_client(settings), settings.dynamodb_table).delete(
        session_hash
    )
    record("probe_started", user_sub=user_sub, session_ended=True)

    # 1. The user-pool API refresh flow is not enabled for this client. A correct
    # SECRET_HASH (HMAC of username + client ID; the username is the sub in an
    # email-sign-in pool) so that only the flow setting can cause a refusal.
    digest = hmac.new(secret.encode(), (user_sub + client_id).encode(), hashlib.sha256).digest()
    try:
        idp.initiate_auth(
            ClientId=client_id,
            AuthFlow="REFRESH_TOKEN_AUTH",
            AuthParameters={
                "REFRESH_TOKEN": original,
                "SECRET_HASH": base64.b64encode(digest).decode(),
            },
        )
        record("refresh_token_auth", refused=False)
    except ClientError as exc:
        record(
            "refresh_token_auth",
            refused=True,
            code=exc.response["Error"]["Code"],
            message=exc.response["Error"]["Message"][:120],
        )

    def refresh(token: str) -> httpx2.Response:
        return httpx2.post(
            f"{domain}/oauth2/token",
            data={"grant_type": "refresh_token", "refresh_token": token},
            auth=auth,
            timeout=15,
        )

    # 2. Rotation: a refresh returns a new refresh token.
    first = refresh(original)
    body = first.json() if first.status_code == 200 else {}
    rotated = body.get("refresh_token")
    record(
        "token_endpoint_refresh",
        status=first.status_code,
        new_refresh_token=bool(rotated) and rotated != original,
        returned=sorted(k for k in body if k.endswith("_token")),
    )
    if not rotated:
        sys.exit("no rotated refresh token; stopping")

    # 3. The old refresh token after the grace period.
    time.sleep(GRACE_SECONDS + 5)
    old = refresh(original)
    record(
        "old_refresh_token_after_grace",
        status=old.status_code,
        error=old.json().get("error") if old.status_code != 200 else None,
    )

    # 4. Revocation ends the new refresh token and the access token issued from it.
    # userInfo accepts our access token (openid scope); GetUser would need the admin scope.
    access = body["access_token"]

    def user_info() -> int:
        return httpx2.get(
            f"{domain}/oauth2/userInfo",
            headers={"Authorization": f"Bearer {access}"},
            timeout=15,
        ).status_code

    before = user_info()
    revoked = httpx2.post(f"{domain}/oauth2/revoke", data={"token": rotated}, auth=auth, timeout=15)
    after = refresh(rotated)
    record(
        "revocation",
        user_info_before=before,
        revoke_status=revoked.status_code,
        refresh_after_revoke=after.status_code,
        refresh_error=after.json().get("error") if after.status_code != 200 else None,
        user_info_after=user_info(),
    )


if __name__ == "__main__":
    main()
