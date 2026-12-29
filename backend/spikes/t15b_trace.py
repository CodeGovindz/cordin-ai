"""Task 15b spike: why did a test case run by the worker leave no telemetry?

In a Lambda function, botocore adds the invocation's trace header to every AWS call. This
invokes one temporary harness three times and counts each session's spans:
  plain     no header (a local run);
  lambda    the header Lambda gives a function without tracing (`Sampled=0`);
  fixed     the same, through the backend's client, which drops it.
Deletes what it creates.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python -u spikes/t15b_trace.py run
    uv run python spikes/t15b_trace.py teardown
"""

import argparse
import json
import os
import secrets
import sys
import time
from functools import partial
from typing import Any, Final

from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for
from cordin.domain.compiler import role_policy
from cordin.integrations.agentcore import bearer_client_factory
from t12_knowledge import put_role

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
ROLE: Final = "cordin-t15b-trace"
HARNESS: Final = "cordin_t15b_trace"
FAMILY: Final = "cordin_t15b"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def ours() -> list[dict[str, Any]]:
    found = control().list_harnesses().get("harnesses", [])
    return [h for h in found if h["harnessName"] == HARNESS]


def create_harness() -> str:
    policy = role_policy(
        region=REGION, account=account_id(), model_ids=[MODEL], harness_family=FAMILY
    )
    role = put_role(
        ROLE,
        "bedrock-agentcore.amazonaws.com",
        f"arn:aws:bedrock-agentcore:{REGION}:{account_id()}:*",
        policy["Statement"],
    )
    deadline = time.monotonic() + 150
    while True:
        try:
            made = control().create_harness(
                harnessName=HARNESS,
                executionRoleArn=role,
                model={"bedrockModelConfig": {"modelId": MODEL, "maxTokens": 100}},
                systemPrompt=[{"text": "Answer in one short sentence."}],
                memory={"disabled": {}},
                maxIterations=2,
                timeoutSeconds=60,
                environment={
                    "agentCoreRuntimeEnvironment": {
                        "lifecycleConfiguration": {
                            "idleRuntimeSessionTimeout": 60,
                            "maxLifetime": 900,
                        }
                    }
                },
                tags={"project": "cordin-ai", "purpose": "t15b-spike"},
            )["harness"]
            break
        except ClientError as exc:  # a new role is not usable at once
            if time.monotonic() > deadline:
                raise
            if exc.response["Error"]["Code"] != "ValidationException":
                raise
            time.sleep(15)
    status, _, final = wait_for(
        lambda: control().get_harness(harnessId=made["harnessId"])["harness"], HARNESS
    )
    if status != "READY":
        raise RuntimeError(f"{status}: {final.get('failureReason')}")
    return str(final["arn"])


def invoke(client: Any, arn: str, case: str) -> str:
    session_id = f"cordin-{secrets.token_hex(16)}"
    stream = client.invoke_harness(
        harnessArn=arn,
        qualifier="DEFAULT",
        runtimeSessionId=session_id,
        messages=[{"role": "user", "content": [{"text": "Say hello."}]}],
    )["stream"]
    text = "".join(e.get("contentBlockDelta", {}).get("delta", {}).get("text", "") for e in stream)
    record("trace_invoked", case=case, answered=bool(text.strip()))
    return session_id


def spans_of(session_id: str, since: int) -> int:
    logs = session().client("logs")
    query = logs.start_query(
        logGroupName="aws/spans",
        startTime=since - 60,
        endTime=int(time.time()) + 60,
        queryString=f'fields @message | filter attributes.session.id = "{session_id}" | limit 100',
    )["queryId"]
    while (found := logs.get_query_results(queryId=query))["status"] in ("Scheduled", "Running"):
        time.sleep(1)
    return len(found["results"])


def run_cases(arn: str) -> None:
    since = int(time.time())
    plain = session().client("bedrock-agentcore")
    sessions = {"plain": invoke(plain, arn, "plain")}
    # What a Lambda function without tracing has in its environment.
    os.environ["AWS_LAMBDA_FUNCTION_NAME"] = "cordin-t15b"
    os.environ["_X_AMZN_TRACE_ID"] = (
        f"Root=1-{int(time.time()):08x}-{secrets.token_hex(12)};"
        f"Parent={secrets.token_hex(8)};Sampled=0"
    )
    try:
        sessions["lambda"] = invoke(session().client("bedrock-agentcore"), arn, "lambda")
        sessions["fixed"] = invoke(bearer_client_factory(REGION)(None), arn, "fixed")
    finally:
        del os.environ["AWS_LAMBDA_FUNCTION_NAME"], os.environ["_X_AMZN_TRACE_ID"]
    for waited in (90, 90):
        time.sleep(waited)
        record("trace_spans", **{case: spans_of(sid, since) for case, sid in sessions.items()})


def attempt(label: str, action: Any) -> None:
    try:
        action()
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code not in ("ResourceNotFoundException", "NoSuchEntity", "NoSuchEntityException"):
            record("trace_teardown_failed", resource=label, error=code)


def teardown() -> None:
    for harness in ours():
        attempt("harness", partial(control().delete_harness, harnessId=harness["harnessId"]))
    deadline = time.monotonic() + 600
    while ours() and time.monotonic() < deadline:
        time.sleep(15)
    logs = session().client("logs")
    prefix = f"/aws/bedrock-agentcore/runtimes/harness_{HARNESS}"
    for group in logs.describe_log_groups(logGroupNamePrefix=prefix)["logGroups"]:
        attempt("log group", partial(logs.delete_log_group, logGroupName=group["logGroupName"]))
    iam = session().client("iam")
    attempt("policy", partial(iam.delete_role_policy, RoleName=ROLE, PolicyName="inline"))
    attempt("role", partial(iam.delete_role, RoleName=ROLE))
    record("trace_left_over", harnesses=len(ours()))


def cmd_run(_: argparse.Namespace) -> None:
    if ours():
        sys.exit("leftovers from an earlier run; run teardown first")
    try:
        run_cases(create_harness())
    finally:
        teardown()
    print(json.dumps({"done": True}))


def cmd_teardown(_: argparse.Namespace) -> None:
    teardown()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
