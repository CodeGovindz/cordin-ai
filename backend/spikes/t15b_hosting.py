"""Task 15b spike: can the backend run on Lambda behind an API Gateway REST API?

Builds the app as a zip for arm64 (no Docker), runs it with the Lambda Web Adapter behind a
temporary REST API with response streaming, and measures: cold start, whether events arrive
as they are sent, what a silent stream and a disconnect do, a 4 MB upload, cookies and
redirects, headers, and the stage throttle. Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t15b_hosting.py run        # about 20 minutes
    uv run python spikes/t15b_hosting.py limits     # only oversized bodies, with the logs
    uv run python spikes/t15b_hosting.py teardown
"""

import argparse
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

import httpx2
from botocore.exceptions import ClientError

from _common import BACKEND, REGION, REPO, Recorder, account_id, session, single_instance_lock

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
NAME: Final = "cordin-t15b-spike"
LOG_GROUP: Final = f"/aws/lambda/{NAME}"
LAYER: Final = f"arn:aws:lambda:{REGION}:753240598075:layer:LambdaAdapterLayerArm64:30"
RUN_SH: Final = (
    "#!/bin/sh\n"
    "PYTHONPATH=$LAMBDA_TASK_ROOT:$PYTHONPATH:$LAMBDA_RUNTIME_DIR "
    "exec python -m uvicorn --port=$PORT --no-access-log t15b_app:app\n"
)


def client(service: str) -> Any:
    return session().client(service)


# ------------------------------------------------------------------ package


def build_zip(work: Path) -> bytes:
    target = work / "package"
    requirements = work / "requirements.txt"
    env = {**os.environ, "UV_LINK_MODE": "copy"}
    export = ["uv", "export", "--no-dev", "--no-emit-project", "--format", "requirements-txt"]
    subprocess.run(  # noqa: S603 (fixed commands, no input)
        [*export, "-o", str(requirements)], cwd=BACKEND, env=env, check=True, capture_output=True
    )
    install = ["uv", "pip", "install", "--target", str(target), "--only-binary=:all:"]
    platform = ["--python-platform", "aarch64-manylinux2014", "--python-version", "3.12"]
    subprocess.run(  # noqa: S603
        [*install, *platform, "-r", str(requirements)],
        cwd=BACKEND,
        env=env,
        check=True,
        capture_output=True,
    )
    # Installed, not copied: `cordin` reads its version from the package metadata.
    subprocess.run(  # noqa: S603
        ["uv", "pip", "install", "--target", str(target), "--no-deps", "."],  # noqa: S607
        cwd=BACKEND,
        env=env,
        check=True,
        capture_output=True,
    )
    shutil.copy(BACKEND / "spikes" / "t15b_app.py", target / "t15b_app.py")
    buffer = io.BytesIO()
    unzipped = 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(target.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                unzipped += path.stat().st_size
                archive.write(path, path.relative_to(target).as_posix())
        # Unix permissions: Lambda runs the script, so it must be executable.
        script = zipfile.ZipInfo("run.sh")
        script.create_system = 3
        script.external_attr = 0o100755 << 16
        archive.writestr(script, RUN_SH)
    packed = buffer.getvalue()
    record(
        "hosting_package",
        unzipped_mb=round(unzipped / 2**20, 1),
        zipped_mb=round(len(packed) / 2**20, 1),
    )
    return packed


# ------------------------------------------------------------------ AWS resources


def create_role() -> str:
    iam = client("iam")
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    role = iam.create_role(RoleName=NAME, AssumeRolePolicyDocument=json.dumps(trust))["Role"]
    logs_arn = f"arn:aws:logs:{REGION}:{account_id()}:log-group:{LOG_GROUP}:*"
    iam.put_role_policy(
        RoleName=NAME,
        PolicyName="inline",
        PolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                        "Resource": logs_arn,
                    }
                ],
            }
        ),
    )
    return str(role["Arn"])


def create_function(package: bytes, token_sha256: str) -> str:
    client("logs").create_log_group(logGroupName=LOG_GROUP)
    client("logs").put_retention_policy(logGroupName=LOG_GROUP, retentionInDays=1)
    role = create_role()
    functions = client("lambda")
    deadline = time.monotonic() + 120
    while True:
        try:
            made = functions.create_function(
                FunctionName=NAME,
                Runtime="python3.12",
                Architectures=["arm64"],
                Role=role,
                Handler="run.sh",
                Code={"ZipFile": package},
                Layers=[LAYER],
                MemorySize=1024,
                Timeout=900,
                Environment={
                    "Variables": {
                        "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",
                        "AWS_LWA_INVOKE_MODE": "response_stream",
                        "AWS_LWA_READINESS_CHECK_PATH": "/health",
                        "PORT": "8080",
                        "TOKEN_SHA256": token_sha256,
                    }
                },
            )
            break
        except ClientError as exc:  # a new role is not usable at once
            if time.monotonic() > deadline:
                raise
            if exc.response["Error"]["Code"] != "InvalidParameterValueException":
                raise
            time.sleep(10)
    functions.get_waiter("function_active_v2").wait(FunctionName=NAME)
    return str(made["FunctionArn"])


def create_api(function_arn: str) -> tuple[str, str]:
    api = client("apigateway")
    api_id = api.create_rest_api(
        name=NAME, binaryMediaTypes=["*/*"], endpointConfiguration={"types": ["REGIONAL"]}
    )["id"]
    root = next(r["id"] for r in api.get_resources(restApiId=api_id)["items"] if r["path"] == "/")
    proxy = api.create_resource(restApiId=api_id, parentId=root, pathPart="{proxy+}")["id"]
    api.put_method(restApiId=api_id, resourceId=proxy, httpMethod="ANY", authorizationType="NONE")
    api.put_integration(
        restApiId=api_id,
        resourceId=proxy,
        httpMethod="ANY",
        type="AWS_PROXY",
        integrationHttpMethod="POST",
        uri=f"arn:aws:apigateway:{REGION}:lambda:path/2021-11-15/functions/"
        f"{function_arn}/response-streaming-invocations",
        responseTransferMode="STREAM",
        timeoutInMillis=900_000,
    )
    client("lambda").add_permission(
        FunctionName=NAME,
        StatementId="apigateway",
        Action="lambda:InvokeFunction",
        Principal="apigateway.amazonaws.com",
        SourceArn=f"arn:aws:execute-api:{REGION}:{account_id()}:{api_id}/*",
    )
    api.create_deployment(restApiId=api_id, stageName="spike")
    return api_id, f"https://{api_id}.execute-api.{REGION}.amazonaws.com/spike"


# ------------------------------------------------------------------ measurements


def read_stream(base: str, headers: dict[str, str], query: str) -> dict[str, Any]:
    """Arrival time of each data line, and how the response ended."""
    started = time.monotonic()
    arrivals: list[float] = []
    status, ended = None, "complete"
    try:
        with httpx2.stream("GET", f"{base}/stream?{query}", headers=headers, timeout=960) as resp:
            status = resp.status_code
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    arrivals.append(round(time.monotonic() - started, 1))
    except httpx2.HTTPError as exc:
        ended = type(exc).__name__
    return {
        "status": status,
        "arrivals": arrivals[:12],
        "events": len(arrivals),
        "ended": ended,
        "seconds": round(time.monotonic() - started, 1),
    }


def function_events() -> list[dict[str, Any]]:
    """The app's own log lines, and Lambda's REPORT lines."""
    logs = client("logs")
    found: list[dict[str, Any]] = []
    pages = logs.get_paginator("filter_log_events").paginate(logGroupName=LOG_GROUP)
    for page in pages:
        for event in page["events"]:
            text = event["message"].strip()
            if text.startswith('{"spike"'):
                found.append(json.loads(text))
            elif text.startswith("REPORT"):
                found.append({"spike": "report", "line": text})
    return found


def show_logs() -> None:
    time.sleep(30)
    try:
        pages = client("logs").get_paginator("filter_log_events").paginate(logGroupName=LOG_GROUP)
        events = sorted(
            (event for page in pages for event in page["events"]), key=lambda e: e["timestamp"]
        )
        lines = [
            f"{time.strftime('%M:%S', time.gmtime(e['timestamp'] / 1000))}"
            f".{e['timestamp'] % 1000:03d} {e['logStreamName'][-4:]} {e['message'].rstrip()}"
            for e in events
        ]
    except ClientError as exc:
        lines = [f"logs not readable: {exc.response['Error']['Code']}"]
    for line in lines[-80:]:
        print("LOG", line.replace(account_id(), "<ACCOUNT_ID>")[:600], flush=True)


def measure(base: str, headers: dict[str, str]) -> None:
    started = time.monotonic()
    health = httpx2.get(f"{base}/health", headers=headers, timeout=60)
    record(
        "hosting_cold_start",
        status=health.status_code,
        seconds=round(time.monotonic() - started, 2),
        import_seconds=health.json().get("import_seconds") if health.status_code == 200 else None,
    )
    if health.status_code != 200:
        raise RuntimeError(f"the app did not answer: {health.status_code} {health.text[:200]}")
    refused = httpx2.get(f"{base}/health", timeout=30)
    record("hosting_without_token", status=refused.status_code)

    record("hosting_stream", **read_stream(base, headers, "label=paced&events=6&gap=2"))

    # Cookies, redirect, empty answer, headers, repeated query values.
    signed = httpx2.get(f"{base}/cookies", headers=headers, timeout=30)
    record(
        "hosting_cookies",
        status=signed.status_code,
        location=signed.headers.get("location"),
        set_cookie_headers=len(signed.headers.get_list("set-cookie")),
        cookie_names=sorted(c.split("=")[0] for c in signed.headers.get_list("set-cookie")),
    )
    empty = httpx2.request("DELETE", f"{base}/nothing", headers=headers, timeout=30)
    record("hosting_no_content", status=empty.status_code, bytes=len(empty.content))
    echoed = httpx2.post(
        f"{base}/echo?tag=a&tag=b%20c",
        headers={
            **headers,
            "Authorization": "Bearer ck_not_a_real_key",
            "X-CSRF-Token": "csrf-value",
            "Cookie": "__Host-one=first; __Host-two=second",
        },
        json={"text": "नमस्ते ✓"},
        timeout=30,
    )
    body = echoed.json() if echoed.headers.get("content-type") == "application/json" else {}
    record(
        "hosting_headers",
        status=echoed.status_code,
        received=body,
        response_headers={
            name: echoed.headers.get(name)
            for name in (
                "content-security-policy",
                "strict-transport-security",
                "x-content-type-options",
                "cache-control",
                "x-request-id",
            )
        },
    )

    # A 4 MB binary upload, the largest Cordin accepts, to a name with a space.
    path = "v1/workspaces/w/connectors/c/documents/a%20b.pdf"
    for label, size in (("exactly_4_mib", 4 * 1024 * 1024), ("one_byte_more", 4 * 1024 * 1024 + 1)):
        data = os.urandom(size)
        sent = httpx2.put(f"{base}/{path}", headers=headers, content=data, timeout=60)
        answer = sent.json() if "json" in sent.headers.get("content-type", "") else {}
        record(
            "hosting_upload",
            case=label,
            status=sent.status_code,
            intact=answer.get("sha256") == hashlib.sha256(data).hexdigest(),
            name=answer.get("name"),
            code=answer.get("error", {}).get("code") if "error" in answer else None,
        )

    # A caller who leaves after three events of a 30 event stream.
    seen = 0
    with httpx2.stream(
        "GET", f"{base}/stream?label=leaver&events=30&gap=1", headers=headers, timeout=120
    ) as resp:
        for line in resp.iter_lines():
            seen += line.startswith("data:")
            if seen == 3:
                break
    record("hosting_disconnect_left", after_events=seen)

    # Silent for longer than 5 minutes, without and with keep-alive comments.
    results: dict[str, dict[str, Any]] = {}

    def quiet(label: str, extra: str) -> None:
        results[label] = read_stream(base, headers, f"label={label}&events=2&gap=330{extra}")

    threads = [
        threading.Thread(target=quiet, args=("silent", "")),
        threading.Thread(target=quiet, args=("kept_alive", "&keepalive=30")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for label, found in results.items():
        record("hosting_quiet", case=label, **found)

    time.sleep(45)  # logs take a moment
    events = function_events()
    for event in events:
        if event["spike"] == "stream_ended":
            record("hosting_stream_ended", **{k: v for k, v in event.items() if k != "spike"})
    reports = [e["line"] for e in events if e["spike"] == "report"]
    inits = [r.split("Init Duration: ")[1].split(" ms")[0] for r in reports if "Init Duration" in r]
    memory = [int(r.split("Max Memory Used: ")[1].split(" MB")[0]) for r in reports]
    record(
        "hosting_lambda_reports",
        requests=len(reports),
        init_ms=inits,
        max_memory_mb=max(memory, default=None),
    )


def measure_limits(api_id: str, base: str, headers: dict[str, str]) -> None:
    """Bodies over the app's limits: 256 KB, and 4 MB for an upload."""
    upload = "v1/workspaces/w/connectors/c/documents/big.pdf"
    cases = [
        ("body_under_256_kb", "POST", "echo", b'{"a":"' + b"x" * 200_000 + b'"}'),
        ("body_over_256_kb", "POST", "echo", b'{"a":"' + b"x" * 300_000 + b'"}'),
        ("upload_one_byte_over", "PUT", upload, os.urandom(4 * 1024 * 1024 + 1)),
        # Past what the app can see: Lambda takes 6 MB (base64 here), API Gateway 10 MB.
        ("upload_5_mib", "PUT", upload, os.urandom(5 * 1024 * 1024)),
        ("upload_11_mib", "PUT", upload, os.urandom(11 * 1024 * 1024)),
    ]
    for label, method, path, data in cases:
        sent = httpx2.request(
            method,
            f"{base}/{path}",
            headers={**headers, "content-type": "application/json"},
            content=data,
            timeout=60,
        )
        record(
            "hosting_limit",
            case=label,
            status=sent.status_code,
            answered_by_app="x-request-id" in sent.headers,
            answer=sent.text[:120],
        )
    show_logs()


def measure_throttle(api_id: str, base: str, headers: dict[str, str]) -> None:
    client("apigateway").update_stage(
        restApiId=api_id,
        stageName="spike",
        patchOperations=[
            {"op": "replace", "path": "/*/*/throttling/rateLimit", "value": "1"},
            {"op": "replace", "path": "/*/*/throttling/burstLimit", "value": "2"},
        ],
    )
    time.sleep(60)  # stage settings take a while to apply

    def call(_: int) -> int:
        return httpx2.get(f"{base}/health", headers=headers, timeout=30).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(call, range(40)))
    record("hosting_throttle", sent=len(codes), by_status={c: codes.count(c) for c in set(codes)})


# ------------------------------------------------------------------ teardown


def attempt(label: str, action: Any) -> None:
    try:
        action()
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code not in ("ResourceNotFoundException", "NotFoundException", "NoSuchEntity"):
            record("hosting_teardown_failed", resource=label, error=code)


def our_apis() -> list[str]:
    return [a["id"] for a in client("apigateway").get_rest_apis()["items"] if a["name"] == NAME]


def teardown() -> None:
    for api_id in our_apis():
        attempt("api", lambda i=api_id: client("apigateway").delete_rest_api(restApiId=i))
        time.sleep(31)  # API Gateway allows one deletion in 30 seconds
    attempt("function", lambda: client("lambda").delete_function(FunctionName=NAME))
    attempt("log group", lambda: client("logs").delete_log_group(logGroupName=LOG_GROUP))
    iam = client("iam")
    attempt("policy", lambda: iam.delete_role_policy(RoleName=NAME, PolicyName="inline"))
    attempt("role", lambda: iam.delete_role(RoleName=NAME))
    functions = client("lambda").list_functions()["Functions"]
    record(
        "hosting_left_over",
        apis=len(our_apis()),
        functions=sum(f["FunctionName"] == NAME for f in functions),
    )


def cmd_run(args: argparse.Namespace) -> None:
    if our_apis():
        sys.exit("leftovers from an earlier run; run teardown first")
    token = secrets.token_urlsafe(32)
    work = Path(tempfile.mkdtemp(prefix="cordin-t15b-"))
    try:
        package = build_zip(work)
        function_arn = create_function(package, hashlib.sha256(token.encode()).hexdigest())
        api_id, base = create_api(function_arn)
        time.sleep(20)  # a new deployment takes a moment to answer
        headers = {"x-spike-token": token}
        for check in args.checks:
            check(api_id, base, headers)
    except Exception:
        show_logs()  # before the teardown deletes them
        raise
    finally:
        teardown()
        shutil.rmtree(work, ignore_errors=True)
    print(json.dumps({"done": True}))


def cmd_teardown(_: argparse.Namespace) -> None:
    teardown()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    everything = [lambda _, base, headers: measure(base, headers), measure_throttle]
    sub.add_parser("run").set_defaults(fn=cmd_run, checks=everything)
    sub.add_parser("limits").set_defaults(fn=cmd_run, checks=[measure_limits])
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
