"""Cognito pre token generation trigger (Task 15, ADR-0016).

The backend refreshes a member's token naming the workspace it is about to call, and this
adds it to the access token as `cordin_workspace`. A harness with per-user tools accepts
only its own workspace's value, so a leaked token reaches one workspace, not all of them.

Only a caller with the app client's secret can send client metadata, which is the backend.
It runs on every sign-in, so it never fails: anything unexpected adds nothing.
"""

import re
from typing import Any

CLAIM = "cordin_workspace"
_WORKSPACE_RE = re.compile(r"ws-[0-9a-f]{24}")


def lambda_handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    request = event.get("request") or {}
    workspace = (request.get("clientMetadata") or {}).get(CLAIM)
    if isinstance(workspace, str) and _WORKSPACE_RE.fullmatch(workspace):
        event["response"] = {
            "claimsAndScopeOverrideDetails": {
                "accessTokenGeneration": {"claimsToAddOrOverride": {CLAIM: workspace}}
            }
        }
    return event
