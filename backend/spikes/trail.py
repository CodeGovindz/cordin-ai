"""Read-only: show recent CloudTrail events that mention a resource (default: R1 role)."""

import json
import sys
from datetime import UTC, datetime, timedelta

import boto3

resource = sys.argv[1] if len(sys.argv) > 1 else "cordin-r1-harness-exec"
minutes = int(sys.argv[2]) if len(sys.argv) > 2 else 45

ct = boto3.session.Session(region_name="us-east-1").client("cloudtrail")
start = datetime.now(UTC) - timedelta(minutes=minutes)
pages = ct.get_paginator("lookup_events").paginate(
    LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": resource}],
    StartTime=start,
)
count = 0
for page in pages:
    for e in page["Events"]:
        count += 1
        detail = json.loads(e["CloudTrailEvent"])
        print(
            json.dumps(
                {
                    "time": str(e["EventTime"]),
                    "event": e["EventName"],
                    "error": detail.get("errorCode"),
                    "errorMessage": detail.get("errorMessage"),
                    "invokedBy": detail.get("userIdentity", {}).get("invokedBy"),
                    "principal": detail.get("userIdentity", {}).get("arn")
                    or detail.get("userIdentity", {}).get("principalId"),
                    "request": detail.get("requestParameters"),
                    "additional": detail.get("additionalEventData"),
                },
                default=str,
            )
        )
print(f"events: {count}")
