"""Read-only probe: the raw HTTP response a JWT harness gives for an invalid bearer token.

botocore reported these rejections as HTTP 500 "Internal Server Error". This sends one
request with an obviously fake token and prints the real status, headers and body, to
tell a genuine server error from a mis-parsed 401/403. No real token is used.

    uv run python spikes/r2_raw_reject.py <harness-arn>
"""

import json
import sys
import uuid

import httpx2

from _common import REGION

KEEP = ("x-amz", "www-auth", "content-type")

harness_arn = sys.argv[1]
fake = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"  # not a valid token
resp = httpx2.post(
    f"https://bedrock-agentcore.{REGION}.amazonaws.com/harnesses/invoke",
    params={"harnessArn": harness_arn},
    headers={
        "Authorization": f"Bearer {fake}",
        "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": f"r2-{uuid.uuid4()}",
    },
    content=json.dumps({"messages": [{"role": "user", "content": [{"text": "hi"}]}]}),
    timeout=30,
)
headers = {k: v for k, v in resp.headers.items() if k.lower().startswith(KEEP)}
print(
    json.dumps({"status": resp.status_code, "headers": headers, "body": resp.text[:500]}, indent=2)
)
