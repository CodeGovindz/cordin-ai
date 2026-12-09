"""Read-only: what the harness stored for its gateway tool, and the workload identities'
allowed OAuth return URLs."""

import json

from _common import redact
from r2_identity import control, find_harness

cp = control()
h = find_harness()
if h is None:
    raise SystemExit("no harness")
print("== harness tools as stored")
print(redact(json.dumps(h.get("tools"), indent=1, default=str)))

print("== workload identities")
token = None
while True:
    page = cp.list_workload_identities(**({"nextToken": token} if token else {}))
    for w in page.get("workloadIdentities", []):
        detail = cp.get_workload_identity(name=w["name"])
        print(
            json.dumps(
                {
                    "name": w["name"],
                    "allowedResourceOauth2ReturnUrls": detail.get(
                        "allowedResourceOauth2ReturnUrls"
                    ),
                }
            )
        )
    token = page.get("nextToken")
    if not token:
        break
