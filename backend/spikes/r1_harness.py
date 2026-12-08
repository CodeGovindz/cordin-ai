"""R1 spike: AgentCore Harness deployment model, timing and model behaviour.

Creates real AWS resources. Run each phase deliberately, in order:

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r1_harness.py setup        # role, Transaction Search, harness v1
    uv run python spikes/r1_harness.py invoke       # scenarios x models, records fixtures
    uv run python spikes/r1_harness.py versions     # N updates, build timing
    uv run python spikes/r1_harness.py endpoints    # 2/3/5 endpoints, repoint, sessions
    uv run python spikes/r1_harness.py teardown     # deletes everything this spike created
    uv run python spikes/r1_harness.py status       # read-only

Every measurement is appended to docs/research/r1/measurements.jsonl. Raw stream events
are saved to tests/fixtures/harness/ for the mapping tests in Task 4 and Task 8.
Nothing here is imported by the application.
"""

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = "us-east-1"
HARNESS_NAME = "cordin_r1_spike"
ROLE_NAME = "cordin-r1-harness-exec"
TAGS = {"project": "cordin-ai", "purpose": "r1-spike"}

MODELS = {
    "nova-micro": "us.amazon.nova-micro-v1:0",
    "nova-2-lite": "us.amazon.nova-2-lite-v1:0",
}
DEFAULT_MODEL = "nova-micro"

# Explicit limits on every harness and every call: cost guardrails, never defaults.
LIMITS = {"maxIterations": 6, "maxTokens": 4000, "timeoutSeconds": 120}
LIFECYCLE = {"idleRuntimeSessionTimeout": 60, "maxLifetime": 900}

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
RESULTS = REPO / "docs" / "research" / "r1"
FIXTURES = BACKEND / "tests" / "fixtures" / "harness"

POLL_SECONDS = 10
BUILD_TIMEOUT_SECONDS = 20 * 60

WEATHER_TOOL = {
    "type": "inline_function",
    "name": "get_weather",
    "config": {
        "inlineFunction": {
            "description": "Get the current weather for a city.",
            "inputSchema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }
    },
}


# --------------------------------------------------------------------------- helpers


def _session() -> boto3.session.Session:
    return boto3.session.Session(region_name=REGION)


@cache
def account_id() -> str:
    """The signed-in account. Read at run time so no account ID is stored in the repo."""
    return str(_session().client("sts").get_caller_identity()["Account"])


def redact(text: str) -> str:
    """Measurements are committed to a public repo; replace the account ID."""
    return text.replace(account_id(), "<account_ID>")


def _cfg(read_timeout: int = 60) -> Config:
    return Config(retries={"max_attempts": 3, "mode": "standard"}, read_timeout=read_timeout)


def control() -> Any:
    return _session().client("bedrock-agentcore-control", config=_cfg())


def data_plane() -> Any:
    return _session().client("bedrock-agentcore", config=_cfg(read_timeout=180))


def record(kind: str, **fields: Any) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    entry = {"at": datetime.now(UTC).isoformat(), "kind": kind, **fields}
    with (RESULTS / "measurements.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(redact(json.dumps(entry, default=str)) + "\n")
    print(redact(json.dumps(entry, default=str)))


def new_session_id() -> str:
    # runtimeSessionId must be >= 33 characters; a hyphenated uuid4 is 36.
    return f"r1-{uuid.uuid4()}"


def wait_for(get: Callable[[], dict[str, Any]], label: str) -> tuple[str, float, dict[str, Any]]:
    """Poll until status is READY or *_FAILED. Returns (status, seconds, last response)."""
    started = time.monotonic()
    while True:
        resp = get()
        status = resp["status"]
        if status == "READY" or status.endswith("FAILED"):
            return status, round(time.monotonic() - started, 1), resp
        if time.monotonic() - started > BUILD_TIMEOUT_SECONDS:
            raise TimeoutError(f"{label} still {status} after {BUILD_TIMEOUT_SECONDS}s")
        time.sleep(POLL_SECONDS)


def find_harness(cp: Any) -> dict[str, Any] | None:
    token: str | None = None
    while True:
        page = cp.list_harnesses(**({"nextToken": token} if token else {}))
        for h in page.get("harnesses", []):
            if h["harnessName"] == HARNESS_NAME:
                return dict(cp.get_harness(harnessId=h["harnessId"])["harness"])
        token = page.get("nextToken")
        if not token:
            return None


def require_harness(cp: Any) -> dict[str, Any]:
    h = find_harness(cp)
    if h is None:
        sys.exit("harness not found: run `setup` first")
    return h


def model_config(key: str) -> dict[str, Any]:
    return {"bedrockModelConfig": {"modelId": MODELS[key], "maxTokens": 1000, "temperature": 0.0}}


# --------------------------------------------------------------------------- setup


def role_documents() -> tuple[dict[str, Any], dict[str, Any]]:
    account = account_id()
    runtime_logs = f"arn:aws:logs:{REGION}:{account}:log-group:/aws/bedrock-agentcore/runtimes/*"
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                # Confused-deputy protection: only harnesses in this account.
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {
                        "aws:SourceArn": [
                            # The harness manages a Runtime, and the Runtime assumes
                            # the role under its own runtime/ ARN (R1 finding).
                            f"arn:aws:bedrock-agentcore:{REGION}:{account}:harness/*",
                            f"arn:aws:bedrock-agentcore:{REGION}:{account}:runtime/*",
                        ]
                    },
                },
            }
        ],
    }
    model_ids = [m.removeprefix("us.") for m in MODELS.values()]
    permissions = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "BedrockSpikeModelsOnly",
                "Effect": "Allow",
                "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                "Resource": [
                    *(
                        f"arn:aws:bedrock:{REGION}:{account}:inference-profile/{p}"
                        for p in MODELS.values()
                    ),
                    *(f"arn:aws:bedrock:*::foundation-model/{m}" for m in model_ids),
                ],
            },
            {
                "Sid": "EcrPublicPull",
                "Effect": "Allow",
                "Action": ["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"],
                "Resource": "*",
            },
            {
                "Sid": "XRay",
                "Effect": "Allow",
                "Action": [
                    "xray:PutTraceSegments",
                    "xray:PutTelemetryRecords",
                    "xray:GetSamplingRules",
                    "xray:GetSamplingTargets",
                ],
                "Resource": "*",
            },
            {
                "Sid": "LogsGroup",
                "Effect": "Allow",
                "Action": ["logs:CreateLogGroup", "logs:DescribeLogStreams"],
                "Resource": runtime_logs,
            },
            {
                "Sid": "LogsDescribe",
                "Effect": "Allow",
                "Action": "logs:DescribeLogGroups",
                "Resource": f"arn:aws:logs:{REGION}:{account}:log-group:*",
            },
            {
                "Sid": "LogsStream",
                "Effect": "Allow",
                "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                "Resource": f"{runtime_logs}:log-stream:*",
            },
            {
                "Sid": "LogsResourcePolicyForSpans",
                "Effect": "Allow",
                "Action": "logs:PutResourcePolicy",
                "Resource": "*",
            },
            {
                "Sid": "Metrics",
                "Effect": "Allow",
                "Action": "cloudwatch:PutMetricData",
                "Resource": "*",
                "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}},
            },
            {
                "Sid": "WorkloadIdentity",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [
                    f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default",
                    f"arn:aws:bedrock-agentcore:{REGION}:{account}:workload-identity-directory/default/workload-identity/harness_{HARNESS_NAME}-*",
                ],
            },
        ],
    }
    return trust, permissions


def ensure_role() -> str:
    iam = _session().client("iam")
    trust, permissions = role_documents()
    try:
        role = iam.get_role(RoleName=ROLE_NAME)["Role"]
        arn = role["Arn"]
        # Rewrite only on a real change. Every IAM write restarts propagation, and a
        # harness created during propagation fails role validation (R1 finding).
        if role["AssumeRolePolicyDocument"] != trust:
            iam.update_assume_role_policy(RoleName=ROLE_NAME, PolicyDocument=json.dumps(trust))
            record("role_trust_updated", note="wait ~60s for IAM propagation before create")
            sys.exit("trust policy changed; re-run setup in about a minute")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(
            RoleName=ROLE_NAME,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="R1 spike: execution role for the cordin_r1_spike harness",
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]["Arn"]
    iam.put_role_policy(
        RoleName=ROLE_NAME, PolicyName="harness-execution", PolicyDocument=json.dumps(permissions)
    )
    return str(arn)


def ensure_transaction_search() -> None:
    account = account_id()
    xray = _session().client("xray")
    current = xray.get_trace_segment_destination()
    if current.get("Destination") == "CloudWatchLogs":
        # PENDING means a previous run already switched it; updates are rejected
        # until the switch finishes, and there is nothing further to change.
        record("transaction_search", state=current.get("Status"))
        return
    logs = _session().client("logs")
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "TransactionSearchXRayAccess",
                "Effect": "Allow",
                "Principal": {"Service": "xray.amazonaws.com"},
                "Action": "logs:PutLogEvents",
                "Resource": [
                    f"arn:aws:logs:{REGION}:{account}:log-group:aws/spans:*",
                    f"arn:aws:logs:{REGION}:{account}:log-group:/aws/application-signals/data:*",
                ],
                "Condition": {
                    "ArnLike": {"aws:SourceArn": f"arn:aws:xray:{REGION}:{account}:*"},
                    "StringEquals": {"aws:SourceAccount": account},
                },
            }
        ],
    }
    logs.put_resource_policy(
        policyName="TransactionSearchXRayAccess", policyDocument=json.dumps(policy)
    )
    xray.update_trace_segment_destination(Destination="CloudWatchLogs")
    record("transaction_search", state="enabled", previous=current)


def cmd_setup(_: argparse.Namespace) -> None:
    role_arn = ensure_role()
    record("role", arn=role_arn)
    ensure_transaction_search()
    cp = control()
    if (existing := find_harness(cp)) is not None and existing["status"] == "CREATE_FAILED":
        cp.delete_harness(harnessId=existing["harnessId"])
        while find_harness(cp) is not None:
            time.sleep(POLL_SECONDS)
        record("deleted_failed_harness", harness_id=existing["harnessId"])
        existing = None
    if existing is not None:
        record("harness_exists", harness_id=existing["harnessId"], status=existing["status"])
        return
    # A freshly created role can take a few seconds to become assumable (IAM is
    # eventually consistent). If create fails with a role error, re-run setup;
    # the role step is idempotent. We do not loop-retry blindly.
    resp = cp.create_harness(
        harnessName=HARNESS_NAME,
        executionRoleArn=role_arn,
        model=model_config(DEFAULT_MODEL),
        systemPrompt=[{"text": "You are a concise assistant used for platform testing."}],
        tools=[WEATHER_TOOL],
        allowedTools=["@get_weather"],
        memory={"disabled": {}},
        truncation={"strategy": "sliding_window"},
        environment={
            "agentCoreRuntimeEnvironment": {
                "lifecycleConfiguration": LIFECYCLE,
                "networkConfiguration": {"networkMode": "PUBLIC"},
            }
        },
        tags=TAGS,
        **LIMITS,
    )["harness"]
    harness_id = resp["harnessId"]
    _, seconds, final = wait_for(
        lambda: cp.get_harness(harnessId=harness_id)["harness"], "create_harness"
    )
    record(
        "create_harness",
        harness_id=harness_id,
        arn=resp["arn"],
        status=final["status"],
        seconds_to_terminal=seconds,
        harness_version=final.get("harnessVersion"),
        failure=final.get("failureReason") or final.get("statusReasons"),
        response_keys=sorted(final.keys()),
    )


# --------------------------------------------------------------------------- invoke


def run_stream(response: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for event in response["stream"]:
        events.append(dict(event))
    return events


def summarize(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    text: list[str] = []
    tool_uses: list[dict[str, Any]] = []
    order: list[str] = []
    stop_reasons: list[str] = []
    usage: dict[str, Any] | None = None
    errors: list[str] = []
    for e in events:
        (kind,) = e.keys()
        order.append(kind)
        body = e[kind]
        if kind == "contentBlockDelta":
            delta = body.get("delta", {})
            if "text" in delta:
                text.append(delta["text"])
        elif kind == "contentBlockStart" and "toolUse" in body.get("start", {}):
            tool_uses.append(body["start"]["toolUse"])
        elif kind == "messageStop":
            stop_reasons.append(body["stopReason"])
        elif kind == "metadata":
            usage = body.get("usage")
        elif kind.endswith("Exception") or kind.endswith("Error"):
            errors.append(kind)
    compressed: list[str] = []
    for k in order:
        if not compressed or compressed[-1] != k:
            compressed.append(k)
    return {
        "text": "".join(text),
        "tool_uses": tool_uses,
        "stop_reasons": stop_reasons,
        "usage": usage,
        "event_order": compressed,
        "errors": errors,
    }


def tool_input(events: list[dict[str, Any]], tool_use_id: str) -> dict[str, Any]:
    index = None
    raw = ""
    for e in events:
        if "contentBlockStart" in e:
            start = e["contentBlockStart"]
            if start.get("start", {}).get("toolUse", {}).get("toolUseId") == tool_use_id:
                index = start["contentBlockIndex"]
        elif "contentBlockDelta" in e and index is not None:
            d = e["contentBlockDelta"]
            if d["contentBlockIndex"] == index and "toolUse" in d["delta"]:
                raw += d["delta"]["toolUse"].get("input", "")
    return dict(json.loads(raw or "{}"))


def save_fixture(name: str, model: str, events: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    path = FIXTURES / f"{name}__{model}.json"
    body = json.dumps({"meta": meta, "events": events}, indent=2, default=str)
    path.write_text(redact(body) + "\n", "utf-8")


def invoke(
    dp: Any, harness: dict[str, Any], session_id: str, messages: list[Any], **extra: Any
) -> tuple[list[dict[str, Any]], float]:
    started = time.monotonic()
    resp = dp.invoke_harness(
        harnessArn=harness["arn"], runtimeSessionId=session_id, messages=messages, **LIMITS, **extra
    )
    events = run_stream(resp)
    return events, round(time.monotonic() - started, 2)


def scenario_text(dp: Any, h: dict[str, Any], model: str) -> None:
    sid = new_session_id()
    msgs = [{"role": "user", "content": [{"text": "In one sentence, what is a unit test?"}]}]
    events, secs = invoke(dp, h, sid, msgs, model=model_config(model))
    save_fixture("text", model, events, {"session": sid})
    record("invoke", scenario="text", model=model, seconds=secs, **summarize(events))


def scenario_structured(dp: Any, h: dict[str, Any], model: str) -> None:
    sid = new_session_id()
    prompt = (
        'Return ONLY a JSON object with keys "city" (string) and "population_millions" '
        "(number) for Tokyo. No prose, no code fences."
    )
    events, secs = invoke(
        dp, h, sid, [{"role": "user", "content": [{"text": prompt}]}], model=model_config(model)
    )
    summary = summarize(events)
    try:
        parsed: Any = json.loads(summary["text"])
        valid = isinstance(parsed, dict) and {"city", "population_millions"} <= parsed.keys()
    except json.JSONDecodeError:
        valid = False
    save_fixture("structured", model, events, {"session": sid})
    record("invoke", scenario="structured", model=model, seconds=secs, json_valid=valid, **summary)


def scenario_inline_tool(dp: Any, h: dict[str, Any], model: str) -> None:
    """Multi-step: model calls the inline tool, we return a result, model answers."""
    sid = new_session_id()
    q = "What's the weather in Seattle and in Austin? Use the tool for each city."
    events, secs = invoke(
        dp, h, sid, [{"role": "user", "content": [{"text": q}]}], model=model_config(model)
    )
    all_events = list(events)
    steps = [summarize(events)]
    for _ in range(4):  # bounded: at most 4 tool handoffs
        summary = steps[-1]
        if not summary["stop_reasons"] or summary["stop_reasons"][-1] != "tool_use":
            break
        results = []
        for use in summary["tool_uses"]:
            args = tool_input(events, use["toolUseId"])
            results.append(
                {
                    "toolResult": {
                        "toolUseId": use["toolUseId"],
                        "content": [{"text": f"{args.get('city', '?')}: 18C, light rain"}],
                        "status": "success",
                    }
                }
            )
        events, more = invoke(
            dp, h, sid, [{"role": "user", "content": results}], model=model_config(model)
        )
        secs += more
        all_events += events
        steps.append(summarize(events))
    save_fixture("inline_tool", model, all_events, {"session": sid, "handoffs": len(steps) - 1})
    record(
        "invoke",
        scenario="inline_tool",
        model=model,
        seconds=round(secs, 2),
        handoffs=len(steps) - 1,
        final_text=steps[-1]["text"],
        per_step=[
            {k: s[k] for k in ("stop_reasons", "tool_uses", "usage", "event_order")} for s in steps
        ],
    )


def scenario_error(dp: Any, h: dict[str, Any]) -> None:
    """A request the harness must reject: toolUse in the final message."""
    sid = new_session_id()
    msgs = [
        {
            "role": "assistant",
            "content": [
                {"toolUse": {"toolUseId": "t1", "name": "get_weather", "input": {"city": "x"}}}
            ],
        }
    ]
    try:
        events, secs = invoke(dp, h, sid, msgs)
        save_fixture("rejected_tool_use", "default", events, {"session": sid})
        record("invoke", scenario="rejected_tool_use", seconds=secs, **summarize(events))
    except ClientError as exc:
        record(
            "invoke",
            scenario="rejected_tool_use",
            raised=exc.response["Error"]["Code"],
            message=exc.response["Error"].get("Message"),
        )


def cmd_invoke(_: argparse.Namespace) -> None:
    cp, dp = control(), data_plane()
    h = require_harness(cp)
    for model in MODELS:
        for scenario in (scenario_text, scenario_structured, scenario_inline_tool):
            try:
                scenario(dp, h, model)
            except ClientError as exc:
                record(
                    "invoke_error",
                    scenario=scenario.__name__,
                    model=model,
                    code=exc.response["Error"]["Code"],
                    message=exc.response["Error"].get("Message"),
                )
    scenario_error(dp, h)


# --------------------------------------------------------------------------- versions


def cmd_versions(args: argparse.Namespace) -> None:
    cp = control()
    h = require_harness(cp)
    # An update while a build is in flight returns ConflictException; settle first.
    status, waited, _ = wait_for(
        lambda: cp.get_harness(harnessId=h["harnessId"])["harness"], "pre-update settle"
    )
    record("pre_update_settle", status=status, seconds_waited=waited)
    for i in range(args.count):
        cp.update_harness(
            harnessId=h["harnessId"],
            systemPrompt=[
                {"text": f"You are a concise assistant used for platform testing (rev {i + 2})."}
            ],
        )
        status, seconds, final = wait_for(
            lambda: cp.get_harness(harnessId=h["harnessId"])["harness"], "update_harness"
        )
        record(
            "update_harness",
            rev=i + 2,
            status=status,
            seconds_to_terminal=seconds,
            harness_version=final.get("harnessVersion"),
            failure=final.get("failureReason") or final.get("statusReasons"),
        )
    versions = cp.list_harness_versions(harnessId=h["harnessId"])
    record("versions", versions=versions.get("harnessVersions", versions))


# --------------------------------------------------------------------------- endpoints


def endpoint_get(cp: Any, harness_id: str, name: str) -> Callable[[], dict[str, Any]]:
    return lambda: dict(
        cp.get_harness_endpoint(harnessId=harness_id, endpointName=name)["endpoint"]
    )


def cmd_endpoints(args: argparse.Namespace) -> None:
    cp, dp = control(), data_plane()
    h = require_harness(cp)
    hid = h["harnessId"]
    status, waited, _ = wait_for(lambda: cp.get_harness(harnessId=hid)["harness"], "settle")
    record("pre_endpoint_settle", status=status, seconds_waited=waited)
    versions = sorted(
        int(v["harnessVersion"])
        for v in cp.list_harness_versions(harnessId=hid).get("harnessVersions", [])
    )
    if len(versions) < 2:
        sys.exit("need at least 2 versions: run `versions` first")
    names = ["live", "previous", "candidate", "spare4", "spare5"][: args.count]
    for i, name in enumerate(names):
        target = str(versions[-1 - (i % len(versions))])
        cp.create_harness_endpoint(harnessId=hid, endpointName=name, targetVersion=target)
        status, seconds, final = wait_for(endpoint_get(cp, hid, name), f"endpoint {name}")
        record(
            "create_endpoint",
            name=name,
            target_version=target,
            status=status,
            seconds_to_terminal=seconds,
            response_keys=sorted(final.keys()),
        )

    # Same session ID across two endpoints: does the second endpoint reuse or reject it?
    sid = new_session_id()
    msg = [{"role": "user", "content": [{"text": "Remember the word PINEAPPLE. Reply OK."}]}]
    follow = [{"role": "user", "content": [{"text": "What word did I ask you to remember?"}]}]
    for qualifier, messages in (("live", msg), ("live", follow), ("previous", follow)):
        try:
            events, secs = invoke(dp, h, sid, messages, qualifier=qualifier)
            record(
                "session_across_endpoints", qualifier=qualifier, seconds=secs, **summarize(events)
            )
        except ClientError as exc:
            record(
                "session_across_endpoints",
                qualifier=qualifier,
                raised=exc.response["Error"]["Code"],
                message=exc.response["Error"].get("Message"),
            )

    # Repoint 'previous' to the newest version: measures a rollback-style switch.
    newest = str(versions[-1])
    cp.update_harness_endpoint(harnessId=hid, endpointName="previous", targetVersion=newest)
    status, seconds, _ = wait_for(endpoint_get(cp, hid, "previous"), "repoint previous")
    record(
        "repoint_endpoint",
        name="previous",
        target_version=newest,
        status=status,
        seconds_to_terminal=seconds,
    )


# --------------------------------------------------------------------------- teardown / status


def cmd_status(_: argparse.Namespace) -> None:
    cp = control()
    h = find_harness(cp)
    if h is None:
        print("no harness")
    else:
        eps = cp.list_harness_endpoints(harnessId=h["harnessId"]).get("endpoints", [])
        print(
            json.dumps(
                {
                    "harness": {k: h.get(k) for k in ("harnessId", "status", "harnessVersion")},
                    "endpoints": [
                        {k: e.get(k) for k in ("name", "endpointName", "status", "targetVersion")}
                        for e in eps
                    ],
                },
                indent=2,
                default=str,
            )
        )
    iam = _session().client("iam")
    try:
        print("role:", iam.get_role(RoleName=ROLE_NAME)["Role"]["Arn"])
    except ClientError:
        print("role: none")


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    h = find_harness(cp)
    if h is not None:
        hid = h["harnessId"]
        for ep in cp.list_harness_endpoints(harnessId=hid).get("endpoints", []):
            name = ep.get("endpointName") or ep.get("name")
            if name and name != "DEFAULT":
                cp.delete_harness_endpoint(harnessId=hid, endpointName=name)
                record("delete_endpoint", name=name)
        # Endpoint deletion is asynchronous; deleting the harness while endpoints are
        # still deleting returns a conflict, so wait for them to disappear first.
        deadline = time.monotonic() + BUILD_TIMEOUT_SECONDS
        while [
            e
            for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", [])
            if (e.get("endpointName") or e.get("name")) != "DEFAULT"
        ]:
            if time.monotonic() > deadline:
                sys.exit("endpoints still deleting; re-run teardown later")
            time.sleep(POLL_SECONDS)
        cp.delete_harness(harnessId=hid)
        record("delete_harness", harness_id=hid)
        while find_harness(cp) is not None:
            if time.monotonic() > deadline:
                sys.exit("harness still deleting; re-run teardown later")
            time.sleep(POLL_SECONDS)
    iam = _session().client("iam")
    try:
        iam.delete_role_policy(RoleName=ROLE_NAME, PolicyName="harness-execution")
        iam.delete_role(RoleName=ROLE_NAME)
        record("delete_role", name=ROLE_NAME)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
    record(
        "teardown_complete", note="Transaction Search left enabled (account setting, no idle cost)"
    )


def single_instance_lock() -> Any:
    """Refuse to run if another spike process is active.

    Two overlapping runs once interleaved harness updates and corrupted the timing
    data. The OS releases the lock when the process exits, even if it is killed.
    """
    RESULTS.mkdir(parents=True, exist_ok=True)
    handle = (RESULTS / ".spike.lock").open("a+")
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another r1_harness.py process is running; stop it first")
    return handle


def main() -> None:
    lock = single_instance_lock()  # held for the life of the process
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    sub.add_parser("invoke").set_defaults(fn=cmd_invoke)
    v = sub.add_parser("versions")
    v.add_argument("--count", type=int, default=3)
    v.set_defaults(fn=cmd_versions)
    e = sub.add_parser("endpoints")
    e.add_argument("--count", type=int, default=3, choices=[2, 3, 5])
    e.set_defaults(fn=cmd_endpoints)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
