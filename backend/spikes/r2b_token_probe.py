"""Root-cause probes for R2b.

`token`: why does the harness gateway tool fail with "You must provide a
ResourceOauth2ReturnUrl"? The harness's own workload identity is service-linked (outside
callers cannot get its tokens), so this uses a probe workload identity of our own and
repeats the request with and without a return URL.

`gateway <email-or-A>`: call the JWT Gateway's GitHub tool directly with a user's
Cognito access token (what our backend would do), bypassing the harness.

Tokens and full authorization URLs are never printed; only outcomes are recorded.

    uv run python spikes/r2b_token_probe.py token
    uv run python spikes/r2b_token_probe.py gateway
"""

import json
import sys
from typing import Any
from urllib.parse import urlparse

import httpx2
from botocore.exceptions import ClientError

from _common import session
from r2_identity import (
    BFF_CLIENT,
    POOL,
    USERS,
    control,
    ensure_user,
    find_client,
    find_pool,
    record,
    sign_in,
)
from r2b_consent import COGNITO_PROVIDER, find_gateway, find_portal

SCOPES = ["openid", "email", "profile"]
PROBE_WORKLOAD = "cordin-r2-probe"
TOOL = "github___getAuthenticatedUser"
MCP_VERSION = "2025-11-25"


def user_a_token() -> str:
    pool_id = find_pool(POOL)
    bff = find_client(pool_id, BFF_CLIENT) if pool_id else None
    if not (pool_id and bff):
        raise SystemExit("R2a resources missing")
    return sign_in(pool_id, bff, USERS[0], ensure_user(pool_id, USERS[0]))["access"]


def portal_callback() -> str:
    portal = find_portal()
    if portal is None:
        raise SystemExit("portal missing")
    return f"{str(portal['portalUrl']).rstrip('/')}/connect/callback"


def outcome(fn: Any) -> dict[str, Any]:
    try:
        resp = fn()
    except ClientError as exc:
        return {
            "ok": False,
            "code": exc.response["Error"]["Code"],
            "message": exc.response["Error"].get("Message"),
        }
    auth_url = resp.get("authorizationUrl")
    return {
        "ok": True,
        "has_access_token": bool(resp.get("accessToken")),
        "authorization_url_host": urlparse(auth_url).netloc if auth_url else None,
        "session_status": resp.get("sessionStatus"),
    }


def cmd_token() -> None:
    cp = control()
    callback = portal_callback()
    try:
        cp.get_workload_identity(name=PROBE_WORKLOAD)
    except ClientError:
        cp.create_workload_identity(
            name=PROBE_WORKLOAD,
            allowedResourceOauth2ReturnUrls=[callback],
            tags={"project": "cordin-ai", "purpose": "r2-spike"},
        )
        record("create_probe_workload", name=PROBE_WORKLOAD)
    data = session().client("bedrock-agentcore")
    wat = outcome(
        lambda: data.get_workload_access_token_for_jwt(
            workloadName=PROBE_WORKLOAD, userToken=user_a_token()
        )
    )
    if not wat["ok"]:
        record("probe_workload_token", **wat)
        return
    token = data.get_workload_access_token_for_jwt(
        workloadName=PROBE_WORKLOAD, userToken=user_a_token()
    )["workloadAccessToken"]
    base = {
        "workloadIdentityToken": token,
        "resourceCredentialProviderName": COGNITO_PROVIDER,
        "scopes": SCOPES,
        "oauth2Flow": "USER_FEDERATION",
    }
    record("probe_without_return_url", **outcome(lambda: data.get_resource_oauth2_token(**base)))
    record(
        "probe_with_return_url",
        return_url=callback,
        **outcome(lambda: data.get_resource_oauth2_token(**base, resourceOauth2ReturnUrl=callback)),
    )


def call_gateway(user_token: str) -> dict[str, Any]:
    """MCP tools/call over HTTP to the gateway, as the user. Returns a summary."""
    gateway = find_gateway()
    if gateway is None:
        raise SystemExit("gateway missing")
    headers = {
        "Authorization": f"Bearer {user_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    url = gateway["gatewayUrl"]
    # The gateway asks for 3LO consent with MCP URL elicitation, which needs protocol
    # 2025-11-25 and a client that declares the `elicitation.url` capability.
    init = httpx2.post(
        url,
        headers=headers,
        timeout=30,
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_VERSION,
                "capabilities": {"elicitation": {"form": {}, "url": {}}},
                "clientInfo": {"name": "cordin-r2b-probe", "version": "0"},
            },
        },
    )
    headers["MCP-Protocol-Version"] = MCP_VERSION
    if sid := init.headers.get("mcp-session-id"):
        headers["Mcp-Session-Id"] = sid
    listed = httpx2.post(
        url, headers=headers, timeout=30, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    called = httpx2.post(
        url,
        headers=headers,
        timeout=60,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": TOOL, "arguments": {}},
        },
    )

    def body(resp: Any) -> Any:
        try:
            return resp.json()
        except json.JSONDecodeError:
            return resp.text[:800]

    tools = body(listed)
    result = body(called)
    text = json.dumps(result)
    init_body = body(init)
    summary: dict[str, Any] = {
        "init_status": init.status_code,
        "negotiated_version": init_body.get("result", {}).get("protocolVersion")
        if isinstance(init_body, dict)
        else str(init_body)[:300],
        "session_header": bool(init.headers.get("mcp-session-id")),
        "list_status": listed.status_code,
        "tools": [t.get("name") for t in tools.get("result", {}).get("tools", [])]
        if isinstance(tools, dict)
        else tools,
        "call_status": called.status_code,
        "mentions_authorization_url": "authorize" in text.lower() or "consent" in text.lower(),
    }
    # The GitHub login is not a secret; keep it so the result is checkable. Drop anything
    # that looks like an authorization URL's query string.
    summary["call_result"] = text if len(text) < 1500 else text[:1500]
    if "?" in summary["call_result"]:
        summary["call_result"] = summary["call_result"].split("?")[0] + "?<query removed>"
    return summary


def cmd_gateway() -> None:
    record("gateway_direct_user_a_never_connected", **call_gateway(user_a_token()))


if __name__ == "__main__":
    {"token": cmd_token, "gateway": cmd_gateway}[sys.argv[1]]()
