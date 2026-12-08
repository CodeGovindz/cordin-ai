"""Offline check: the R1 spike's requests pass botocore's parameter validation.

Validates each request against the operation's input shape in botocore's bundled
service model, exactly as the client does before sending. No AWS call is made.
"""

from typing import Any

import botocore.session
from botocore.validate import ParamValidator

import r1_harness as r1

HID = "cordin_r1_spike-abc1234567"
ACCOUNT = "123456789012"  # documentation example account; no AWS call is made
ARN = f"arn:aws:bedrock-agentcore:{r1.REGION}:{ACCOUNT}:harness/{HID}"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/{r1.ROLE_NAME}"
TOOL_RESULT = {"toolResult": {"toolUseId": "t1", "content": [{"text": "ok"}], "status": "success"}}

REQUESTS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "bedrock-agentcore-control",
        "CreateHarness",
        {
            "harnessName": r1.HARNESS_NAME,
            "executionRoleArn": ROLE,
            "model": r1.model_config(r1.DEFAULT_MODEL),
            "systemPrompt": [{"text": "x"}],
            "tools": [r1.WEATHER_TOOL],
            "allowedTools": ["@get_weather"],
            "memory": {"disabled": {}},
            "truncation": {"strategy": "sliding_window"},
            "environment": {
                "agentCoreRuntimeEnvironment": {
                    "lifecycleConfiguration": r1.LIFECYCLE,
                    "networkConfiguration": {"networkMode": "PUBLIC"},
                }
            },
            "tags": r1.TAGS,
            **r1.LIMITS,
        },
    ),
    (
        "bedrock-agentcore-control",
        "UpdateHarness",
        {"harnessId": HID, "systemPrompt": [{"text": "y"}]},
    ),
    (
        "bedrock-agentcore-control",
        "CreateHarnessEndpoint",
        {"harnessId": HID, "endpointName": "live", "targetVersion": "2"},
    ),
    (
        "bedrock-agentcore-control",
        "UpdateHarnessEndpoint",
        {"harnessId": HID, "endpointName": "previous", "targetVersion": "3"},
    ),
    (
        "bedrock-agentcore",
        "InvokeHarness",
        {
            "harnessArn": ARN,
            "runtimeSessionId": r1.new_session_id(),
            "messages": [{"role": "user", "content": [{"text": "hi"}]}],
            "model": r1.model_config("nova-2-lite"),
            "qualifier": "live",
            **r1.LIMITS,
        },
    ),
    (
        "bedrock-agentcore",
        "InvokeHarness",
        {
            "harnessArn": ARN,
            "runtimeSessionId": r1.new_session_id(),
            "messages": [{"role": "user", "content": [TOOL_RESULT]}],
            **r1.LIMITS,
        },
    ),
]


def main() -> None:
    session = botocore.session.get_session()
    validator = ParamValidator()
    failures = 0
    for service, operation, params in REQUESTS:
        shape = session.get_service_model(service).operation_model(operation).input_shape
        report = validator.validate(params, shape)
        if report.has_errors():
            failures += 1
            print(f"FAIL {operation}:\n{report.generate_report()}")
        else:
            print(f"ok   {operation}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
