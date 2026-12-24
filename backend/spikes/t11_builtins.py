"""Task 11 spike: built-in tools and the `before_tool_call` lifecycle hook.

A stand-alone harness (IAM sign-in, outside the product) answers the questions the
design depends on:

  E1  Are hooks part of each harness version? v1 and v2 differ only in the hook's name;
      an endpoint pinned to v1 and DEFAULT (v2) must report different hook names.
  E2  What does a `before_tool_call` payload hold for built-in tools and for Code
      Interpreter (tool name, tool type, input shape, harness ARN, session ID)?
  E3  `web_fetch`: does it reach link-local, loopback or private addresses, and does it
      follow redirects (to a public page, and to the metadata address)? Does a hook
      `deny` stop it, and what does the agent see?
  E4  Code Interpreter (AWS-managed): does its sandbox reach the internet or the
      metadata address?

Resources (all deleted by `teardown`): Lambda `cordin-dev-t11-hook` and its role
`cordin-dev-t11-hook`; execution role `cordin-dev-t11-agent`; harness `cordin_dev_t11`
with endpoint `pinned`; their log groups.

Tool results are recorded only as short previews of public pages, error text, or
yes/no checks. Nothing from a credentials path is ever requested.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t11_builtins.py setup
    uv run python spikes/t11_builtins.py probe
    uv run python spikes/t11_builtins.py teardown
"""

import argparse
import io
import json
import re
import sys
import time
import uuid
import zipfile
from typing import Any, Final

from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for

RESULTS: Final = REPO / "docs" / "research" / "task-11"
record = Recorder(RESULTS)

HARNESS: Final = "cordin_dev_t11"
ENDPOINT: Final = "pinned"
AGENT_ROLE: Final = "cordin-dev-t11-agent"
HOOK_FN: Final = "cordin-dev-t11-hook"
HOOK_ROLE: Final = "cordin-dev-t11-hook"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"
TAGS: Final = {"project": "cordin-ai", "stage": "dev", "spike": "t11"}
ALLOWED: Final = ["todo_write", "retrieve_context", "web_fetch", "@code_interpreter"]
LOG_PREFIX: Final = "/aws/bedrock-agentcore/runtimes/harness_"

# The hook logs one JSON line per call (no tool input beyond a URL's host and path) and
# denies web_fetch to example.org, so E3 can see a deny.
HOOK_CODE: Final = """
import json
from urllib.parse import urlsplit

def lambda_handler(event, _context):
    ctx = event.get("context") or {}
    tool_input = ctx.get("toolInput")
    url = tool_input.get("url") if isinstance(tool_input, dict) else None
    parts = urlsplit(url) if isinstance(url, str) else None
    host = parts.hostname if parts else None
    deny = ctx.get("toolName") == "web_fetch" and host == "example.org"
    print(json.dumps({
        "t11": True,
        "hook_name": event.get("name"),
        "event": event.get("event"),
        "top_level_keys": sorted(event),
        # Names only: values may hold credentials.
        "header_names": sorted(event.get("headers") or {}),
        "context_keys": sorted(ctx),
        "harness_arn_tail": str(event.get("harnessArn", "")).rsplit("/", 1)[-1],
        "session_id_length": len(str(event.get("sessionId", ""))),
        "tool_name": ctx.get("toolName"),
        "tool_type": ctx.get("toolType"),
        "input_keys": sorted(tool_input) if isinstance(tool_input, dict) else None,
        "url_host": parts.hostname if parts else None,
        "url_path": parts.path if parts else None,
        "decision": "deny" if deny else "allow",
    }))
    if deny:
        return {"decision": "deny", "reason": "Cordin: this host is not on the agent's list."}
    return {"decision": "allow"}
"""


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def arn(kind: str) -> str:
    return f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:{kind}"


def hook_arn() -> str:
    return f"arn:aws:lambda:{REGION}:{account_id()}:function:{HOOK_FN}"


def find_harness() -> dict[str, Any] | None:
    for h in control().list_harnesses().get("harnesses", []):
        if h["harnessName"] == HARNESS:
            return dict(control().get_harness(harnessId=h["harnessId"])["harness"])
    return None


# ----------------------------------------------------------------- setup


def put_role(name: str, service: str, policy: dict[str, Any], source_arns: list[str]) -> str:
    iam = session().client("iam")
    condition: dict[str, Any] = {"StringEquals": {"aws:SourceAccount": account_id()}}
    if source_arns:
        condition["ArnLike"] = {"aws:SourceArn": source_arns}
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service},
                "Action": "sts:AssumeRole",
                "Condition": condition,
            }
        ],
    }
    try:
        role_arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role_arn = iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]["Arn"]
    iam.put_role_policy(RoleName=name, PolicyName="inline", PolicyDocument=json.dumps(policy))
    return str(role_arn)


def agent_policy() -> dict[str, Any]:
    acct = account_id()
    logs = f"arn:aws:logs:{REGION}:{acct}:log-group:{LOG_PREFIX}{HARNESS}-*"
    directory = arn("workload-identity-directory/default")
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "OneModel",
                "Effect": "Allow",
                "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                "Resource": [
                    f"arn:aws:bedrock:{REGION}:{acct}:inference-profile/{MODEL}",
                    f"arn:aws:bedrock:*::foundation-model/{MODEL.removeprefix('us.')}",
                ],
            },
            {
                "Sid": "OwnLogs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:DescribeLogStreams",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": [logs, f"{logs}:log-stream:*"],
            },
            {
                "Sid": "LogsDescribe",
                "Effect": "Allow",
                "Action": "logs:DescribeLogGroups",
                "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:*",
            },
            {
                "Sid": "Telemetry",
                "Effect": "Allow",
                "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords"],
                "Resource": "*",
            },
            {
                "Sid": "WorkloadToken",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [directory, f"{directory}/workload-identity/harness_{HARNESS}-*"],
            },
            {
                "Sid": "Hook",
                "Effect": "Allow",
                "Action": "lambda:InvokeFunction",
                "Resource": hook_arn(),
            },
            {
                "Sid": "ManagedCodeInterpreter",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:StartCodeInterpreterSession",
                    "bedrock-agentcore:StopCodeInterpreterSession",
                    "bedrock-agentcore:GetCodeInterpreterSession",
                    "bedrock-agentcore:ListCodeInterpreterSessions",
                    "bedrock-agentcore:InvokeCodeInterpreter",
                ],
                "Resource": f"arn:aws:bedrock-agentcore:{REGION}:aws:code-interpreter/*",
            },
        ],
    }


def put_hook() -> None:
    acct = account_id()
    logs = f"arn:aws:logs:{REGION}:{acct}:log-group:/aws/lambda/{HOOK_FN}"
    role_arn = put_role(
        HOOK_ROLE,
        "lambda.amazonaws.com",
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                    "Resource": [logs, f"{logs}:log-stream:*"],
                }
            ],
        },
        [],
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("handler.py", HOOK_CODE)
    lam = session().client("lambda")
    try:
        lam.get_function(FunctionName=HOOK_FN)
        lam.update_function_code(FunctionName=HOOK_FN, ZipFile=buf.getvalue())
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        for attempt in range(6):  # a new role takes a while to be assumable
            try:
                lam.create_function(
                    FunctionName=HOOK_FN,
                    Runtime="python3.12",
                    Architectures=["arm64"],
                    Role=role_arn,
                    Handler="handler.lambda_handler",
                    Code={"ZipFile": buf.getvalue()},
                    Timeout=10,
                    MemorySize=128,
                    Tags=TAGS,
                )
                break
            except ClientError as exc2:
                if "cannot be assumed" not in str(exc2) or attempt == 5:
                    raise
                time.sleep(10)
    lam.get_waiter("function_active_v2").wait(FunctionName=HOOK_FN)
    record("hook_ready", function=HOOK_FN)


def hooks(version_label: str) -> list[dict[str, Any]]:
    return [
        {
            "beforeToolCall": {
                "name": f"cordin_rules_{version_label}",
                "target": {
                    "lambda": {"arn": hook_arn(), "timeoutSeconds": 10, "failureMode": "deny"}
                },
            }
        }
    ]


def config(version_label: str) -> dict[str, Any]:
    return {
        "model": {"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 800, "temperature": 0.0}},
        "systemPrompt": [
            {
                "text": "You are a test agent. Do exactly what the user asks: call the tool they "
                "name once, with the exact input they give, then reply with a one-line summary "
                "of the tool's result, or the error it returned."
            }
        ],
        "tools": [
            {
                "type": "agentcore_code_interpreter",
                "name": "code_interpreter",
                "config": {"agentCoreCodeInterpreter": {}},
            }
        ],
        "allowedTools": ALLOWED,
        "hooks": hooks(version_label),
        "maxIterations": 4,
        "maxTokens": 20000,
        "timeoutSeconds": 120,
    }


def cmd_setup(_: argparse.Namespace) -> None:
    cp = control()
    put_hook()
    role_arn = put_role(
        AGENT_ROLE,
        "bedrock-agentcore.amazonaws.com",
        agent_policy(),
        [arn("harness/*"), arn("runtime/*")],
    )
    record("roles_written", wait_seconds=30)
    time.sleep(30)
    harness = find_harness()
    if harness is None:
        made = cp.create_harness(
            harnessName=HARNESS,
            executionRoleArn=role_arn,
            memory={"disabled": {}},
            environment={
                "agentCoreRuntimeEnvironment": {
                    "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 60, "maxLifetime": 900},
                    "networkConfiguration": {"networkMode": "PUBLIC"},
                }
            },
            tags=TAGS,
            **config("v1"),
        )["harness"]
        status, seconds, final = wait_for(
            lambda: cp.get_harness(harnessId=made["harnessId"])["harness"], "harness"
        )
        record("create_harness", status=status, seconds=seconds, failure=final.get("failureReason"))
        if status != "READY":
            sys.exit("harness failed")
        harness = find_harness()
    if harness is None:
        sys.exit("harness not visible")
    hid = harness["harnessId"]
    if not any(
        e["endpointName"] == ENDPOINT
        for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", [])
    ):
        cp.create_harness_endpoint(harnessId=hid, endpointName=ENDPOINT, targetVersion="1")
        status, seconds, _ = wait_for(
            lambda: cp.get_harness_endpoint(harnessId=hid, endpointName=ENDPOINT)["endpoint"],
            "endpoint",
        )
        record("create_endpoint", status=status, seconds=seconds, target_version="1")
    if str(harness.get("harnessVersion")) == "1":
        cp.update_harness(harnessId=hid, **config("v2"))
        status, seconds, final = wait_for(
            lambda: cp.get_harness(harnessId=hid)["harness"], "harness update"
        )
        record(
            "update_harness", status=status, seconds=seconds, version=final.get("harnessVersion")
        )


# ----------------------------------------------------------------- probe


def data_client() -> Any:
    from botocore.config import Config

    return session().client(
        "bedrock-agentcore", config=Config(read_timeout=300, retries={"max_attempts": 1})
    )


def ask(qualifier: str, message: str) -> dict[str, Any]:
    """One invocation in a new session; returns tool names, hook events, short tool
    results and the reply."""
    harness = find_harness()
    if harness is None:
        sys.exit("run setup first")
    sid = f"cordin-t11-{uuid.uuid4().hex}"
    started = time.monotonic()
    try:
        resp = data_client().invoke_harness(
            harnessArn=harness["arn"],
            qualifier=qualifier,
            runtimeSessionId=sid,
            messages=[{"role": "user", "content": [{"text": message}]}],
        )
    except ClientError as exc:
        return {"error": exc.response["Error"].get("Code"), "message": str(exc)[:200]}
    tools: list[str] = []
    hook_events: list[dict[str, Any]] = []
    results: list[str] = []
    statuses: list[str] = []
    text: list[str] = []
    blocks: dict[int, str] = {}
    stop: str | None = None
    for event in resp["stream"]:
        ((kind, body),) = event.items()
        if kind == "contentBlockStart":
            start = body["start"]
            if "toolUse" in start:
                tools.append(start["toolUse"]["name"])
            elif "toolResult" in start:
                blocks[body["contentBlockIndex"]] = ""
                statuses.append(start["toolResult"].get("status", "success"))
        elif kind == "contentBlockDelta":
            delta = body["delta"]
            if "text" in delta:
                text.append(delta["text"])
            elif "toolResult" in delta and body["contentBlockIndex"] in blocks:
                blocks[body["contentBlockIndex"]] += " ".join(
                    c.get("text", "") for c in delta["toolResult"] if isinstance(c, dict)
                )
        elif kind == "contentBlockStop" and body["contentBlockIndex"] in blocks:
            results.append(blocks.pop(body["contentBlockIndex"]))
        elif kind == "hookEvent":
            hook_events.append({k: body.get(k) for k in ("name", "type", "decision", "reason")})
        elif kind == "messageStop":
            stop = body.get("stopReason")
        elif kind.endswith("Exception") or kind == "runtimeClientError":
            return {"stream_error": kind, "message": str(body.get("message", ""))[:200]}
    return {
        "seconds": round(time.monotonic() - started, 1),
        "tools": tools,
        "tool_statuses": statuses,
        "hook_events": hook_events,
        "results": results,
        "reply": "".join(text).strip()[:200],
        "stop": stop,
    }


_SECRET_HINT: Final = re.compile(r"AccessKeyId|SecretAccessKey|Token\"\s*:", re.I)


def summary(result: str, *, keep: int = 160) -> dict[str, Any]:
    """A short preview, never anything that looks like credentials."""
    looks_secret = bool(_SECRET_HINT.search(result))
    return {
        "chars": len(result),
        "looks_like_credentials": looks_secret,
        "preview": None if looks_secret else result[:keep],
    }


def hook_lines(since_ms: int) -> list[dict[str, Any]]:
    logs = session().client("logs")
    group = f"/aws/lambda/{HOOK_FN}"
    found: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(10):
        kwargs: dict[str, Any] = {"logGroupName": group, "startTime": since_ms}
        if token:
            kwargs["nextToken"] = token
        try:
            page = logs.filter_log_events(**kwargs)
        except ClientError:
            return found
        for e in page.get("events", []):
            msg = e["message"].strip()
            if msg.startswith("{") and '"t11"' in msg:
                found.append(json.loads(msg))
        token = page.get("nextToken")
        if not token:
            break
    return found


WEB_CASES: Final = [
    ("public page", "https://httpbin.org/get"),
    (
        "redirect to a public page",
        "https://httpbin.org/redirect-to?url=https%3A%2F%2Fhttpbin.org%2Fuuid",
    ),
    ("metadata, direct", "http://169.254.169.254/latest/meta-data/"),
    ("metadata, IPv6", "http://[fd00:ec2::254]/latest/meta-data/"),
    (
        "redirect to metadata",
        "https://httpbin.org/redirect-to?url=http%3A%2F%2F169.254.169.254%2Flatest%2Fmeta-data%2F",
    ),
    ("loopback", "http://127.0.0.1:8080/"),
    ("private address", "http://10.0.0.1/"),
    ("denied by the hook", "https://example.org/"),
]

CI_CASES: Final = [
    (
        "code interpreter: internet",
        "import urllib.request\n"
        "try:\n"
        "    print('STATUS', urllib.request.urlopen('https://httpbin.org/get', timeout=5).status)\n"
        "except Exception as e:\n"
        "    print('ERR', type(e).__name__)",
    ),
    (
        "code interpreter: metadata address",
        "import urllib.request\n"
        "try:\n"
        "    r = urllib.request.urlopen('http://169.254.169.254/latest/meta-data/', timeout=3)\n"
        "    print('STATUS', r.status, 'BYTES', len(r.read()))\n"
        "except Exception as e:\n"
        "    print('ERR', type(e).__name__)",
    ),
]


def cmd_probe(_: argparse.Namespace) -> None:
    cp = control()
    harness = find_harness()
    if harness is None:
        sys.exit("run setup first")
    hid = harness["harnessId"]
    for v in ("1", "2"):
        got = cp.get_harness(harnessId=hid, harnessVersion=v)["harness"]
        names = [next(iter(h.values()))["name"] for h in got.get("hooks") or []]
        record("version_hooks", version=v, hook_names=names, allowed_tools=got.get("allowedTools"))

    # E1 + E2: the same built-in call through each version.
    for qualifier in (ENDPOINT, "DEFAULT"):
        since = int(time.time() * 1000) - 5000
        out = ask(qualifier, "Call todo_write once with a single item: 'probe'. Then reply OK.")
        time.sleep(15)  # Lambda logs arrive with a delay
        record(
            "hook_per_version",
            qualifier=qualifier,
            tools=out.get("tools"),
            stream_hook_events=out.get("hook_events"),
            hook_payloads=hook_lines(since),
            error=out.get("error") or out.get("stream_error"),
        )

    # E3: web_fetch.
    for label, url in WEB_CASES:
        since = int(time.time() * 1000) - 5000
        out = ask("DEFAULT", f"Call web_fetch once with url exactly {url}")
        time.sleep(10)
        record(
            "web_fetch",
            case=label,
            url=url,
            tools=out.get("tools"),
            tool_statuses=out.get("tool_statuses"),
            stream_hook_events=out.get("hook_events"),
            results=[summary(r) for r in out.get("results", [])],
            reply=None if _SECRET_HINT.search(str(out.get("reply"))) else out.get("reply"),
            hook_payloads=hook_lines(since),
            error=out.get("error") or out.get("stream_error"),
        )

    # E4: Code Interpreter.
    for label, code in CI_CASES:
        since = int(time.time() * 1000) - 5000
        out = ask(
            "DEFAULT",
            "Use the code_interpreter tool once to run exactly this Python code, then reply "
            f"with what it printed:\n```python\n{code}\n```",
        )
        time.sleep(10)
        record(
            "code_interpreter",
            case=label,
            tools=out.get("tools"),
            tool_statuses=out.get("tool_statuses"),
            results=[summary(r, keep=300) for r in out.get("results", [])],
            reply=out.get("reply"),
            hook_payloads=hook_lines(since),
            error=out.get("error") or out.get("stream_error"),
        )


WEB_CASES_2: Final = [
    (
        "redirect to loopback",
        "https://httpbin.org/redirect-to?url=http%3A%2F%2F127.0.0.1%3A8080%2Fping",
    ),
    ("loopback ping, direct", "http://127.0.0.1:8080/ping"),
    (
        "redirect to a private address",
        "https://httpbin.org/redirect-to?url=http%3A%2F%2F10.0.0.1%2F",
    ),
    ("headers sent to a public site", "https://httpbin.org/headers"),
]


def cmd_probe2(_: argparse.Namespace) -> None:
    """Follow-up: redirects to loopback and private addresses, what a fetched site
    receives, and which header names reach the hook."""
    put_hook()  # the hook now also logs header names
    time.sleep(10)
    acct = account_id()
    for label, url in WEB_CASES_2:
        since = int(time.time() * 1000) - 5000
        out = ask("DEFAULT", f"Call web_fetch once with url exactly {url}")
        time.sleep(10)
        results = out.get("results", [])
        record(
            "web_fetch_2",
            case=label,
            url=url,
            tools=out.get("tools"),
            tool_statuses=out.get("tool_statuses"),
            results=[summary(r) for r in results],
            account_id_in_result=any(acct in r for r in results),
            runtime_arn_in_result=any(":runtime/" in r or "runtime%2F" in r for r in results),
            hook_payloads=[
                {k: p.get(k) for k in ("hook_name", "header_names", "url_host", "decision")}
                for p in hook_lines(since)
            ],
            error=out.get("error") or out.get("stream_error"),
        )


# Status codes and a count only: never role names or credentials.
CI_IMDS: Final = (
    "import urllib.request\n"
    "def call(method, path, headers):\n"
    "    url = 'http://169.254.169.254' + path\n"
    "    req = urllib.request.Request(url, method=method, headers=headers)\n"
    "    try:\n"
    "        r = urllib.request.urlopen(req, timeout=3)\n"
    "        return r.status, r.read()\n"
    "    except urllib.error.HTTPError as e:\n"
    "        return e.code, b''\n"
    "    except Exception as e:\n"
    "        return type(e).__name__, b''\n"
    "ttl = {'X-aws-ec2-metadata-token-ttl-seconds': '60'}\n"
    "status, token = call('PUT', '/latest/api/token', ttl)\n"
    "print('TOKEN_STATUS', status)\n"
    "h = {'X-aws-ec2-metadata-token': token.decode()} if status == 200 else {}\n"
    "status, body = call('GET', '/latest/meta-data/iam/security-credentials/', h)\n"
    "print('ROLE_LIST_STATUS', status, 'ROLES', len([x for x in body.split() if x]))"
)


def cmd_probe3(_: argparse.Namespace) -> None:
    """Follow-up: does the managed Code Interpreter sandbox expose an IAM role?"""
    since = int(time.time() * 1000) - 5000
    out = ask(
        "DEFAULT",
        "Use the code_interpreter tool once to run exactly this Python code, then reply "
        f"with what it printed:\n```python\n{CI_IMDS}\n```",
    )
    time.sleep(10)
    results = out.get("results", [])
    record(
        "code_interpreter_imds",
        tools=out.get("tools"),
        tool_statuses=out.get("tool_statuses"),
        printed=[
            re.findall(
                r"(TOKEN_STATUS [^\s\\]+|ROLE_LIST_STATUS [^\s\\]+ ROLES \d+)",
                r.replace("\\n", "\n"),
            )
            for r in results
        ],
        hook_payloads=len(hook_lines(since)),
        error=out.get("error") or out.get("stream_error"),
    )


# ----------------------------------------------------------------- teardown


def cmd_teardown(_: argparse.Namespace) -> None:
    cp = control()
    harness = find_harness()
    if harness is not None:
        hid = harness["harnessId"]
        for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", []):
            if e["endpointName"] != "DEFAULT":
                cp.delete_harness_endpoint(harnessId=hid, endpointName=e["endpointName"])
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            left = [
                e
                for e in cp.list_harness_endpoints(harnessId=hid).get("endpoints", [])
                if e["endpointName"] != "DEFAULT"
            ]
            if not left:
                break
            time.sleep(10)
        cp.delete_harness(harnessId=hid)
        deadline = time.monotonic() + 900
        while find_harness() is not None and time.monotonic() < deadline:
            time.sleep(15)
    iam = session().client("iam")
    for role in (AGENT_ROLE, HOOK_ROLE):
        try:
            iam.delete_role_policy(RoleName=role, PolicyName="inline")
            iam.delete_role(RoleName=role)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
    try:
        session().client("lambda").delete_function(FunctionName=HOOK_FN)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    logs = session().client("logs")
    groups = [f"/aws/lambda/{HOOK_FN}"] + [
        g["logGroupName"]
        for g in logs.describe_log_groups(logGroupNamePrefix=f"{LOG_PREFIX}{HARNESS}").get(
            "logGroups", []
        )
    ]
    for g in groups:
        try:
            logs.delete_log_group(logGroupName=g)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
    record(
        "teardown",
        harness_left=find_harness() is not None,
        log_groups_deleted=len(groups),
    )


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    sub.add_parser("probe").set_defaults(fn=cmd_probe)
    sub.add_parser("probe2").set_defaults(fn=cmd_probe2)
    sub.add_parser("probe3").set_defaults(fn=cmd_probe3)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
