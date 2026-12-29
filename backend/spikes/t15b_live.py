"""Task 15b live test: the product over the hosted API.

It signs a throwaway test user in by writing their session into the hosted table (the
owner's AWS access), then uses only HTTPS: publish through the worker, invoke in one reply
and as a stream, a conversation, connectors and documents, a second version with tools,
drift, the rate limit and deletion. It removes the test user's rows afterwards.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python -u spikes/t15b_live.py run

Until the `api` DNS record exists, the address is pointed at API Gateway in this process.
"""

import argparse
import json
import secrets
import socket
import sys
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2

from _common import REPO, Recorder, account_id, session, single_instance_lock
from cordin.api.security import CSRF_HEADER, SESSION_COOKIE
from cordin.repositories.sessions import Session, SessionRepository, secret_hash
from cordin.repositories.workspaces import WorkspaceRepository

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
HOST: Final = "api.cordin.tech"
TABLE: Final = "cordin-dev-app"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"
FAILURES: list[str] = []


def point_the_name_at_aws() -> bool:
    """True if public DNS already answers; otherwise resolve the name here."""
    try:
        socket.getaddrinfo(HOST, 443)
        return True
    except socket.gaierror:
        pass
    stack = session().client("cloudformation").describe_stacks(StackName="cordin-dev-app")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Stacks"][0]["Outputs"]}
    real = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        return real(outputs["DnsTarget"] if host == HOST else host, *args, **kwargs)

    socket.getaddrinfo = resolve
    return False


def step(name: str, action: Callable[[], Any]) -> Any:
    """Record the outcome and go on, so that one run finds every problem."""
    started = time.monotonic()
    try:
        found = action()
    except Exception as exc:  # noqa: BLE001 (the report is the point)
        FAILURES.append(name)
        record("hosted_step", step=name, ok=False, error=type(exc).__name__, message=str(exc)[:400])
        return None
    record("hosted_step", step=name, ok=True, seconds=round(time.monotonic() - started, 1))
    return found


def expect(response: httpx2.Response, status: int = 200) -> Any:
    if response.status_code != status:
        raise RuntimeError(f"{response.status_code} {response.text[:300]}")
    return response.json() if response.content else None


def wait(done: Callable[[], Any], timeout: int = 900, every: float = 4) -> Any:
    started = time.monotonic()
    while not (found := done()):
        if time.monotonic() - started > timeout:
            raise TimeoutError("gave up waiting")
        time.sleep(every)
    return found


class TestUser:
    """A signed-in browser for a user who exists only in the table."""

    def __init__(self) -> None:
        dynamodb = session().client("dynamodb")
        self.sub = str(uuid.uuid4())
        self.workspace = WorkspaceRepository(dynamodb, TABLE).ensure_default(
            self.sub, None, "t15b live test"
        )
        self.keys: list[str] = []  # API key principals, which have usage rows too
        cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.session_hash = secret_hash(cookie)
        now = datetime.now(UTC)
        later = now + timedelta(hours=2)  # no refresh: there is no Cognito token behind it
        SessionRepository(dynamodb, TABLE).create(
            Session(
                session_hash=self.session_hash,
                user_sub=self.sub,
                email=None,
                tenant_id=self.workspace,
                csrf_token=csrf,
                access_token="t15b-not-a-token",  # noqa: S106 (deliberately not one)
                refresh_token="t15b-not-a-token",  # noqa: S106
                access_expires_at=later,
                created_at=now,
                last_seen_at=now,
                expires_at=later,
            )
        )
        self.http = httpx2.Client(
            base_url=f"https://{HOST}",
            headers={CSRF_HEADER: csrf, "Cookie": f"{SESSION_COOKIE}={cookie}"},
            timeout=300,
        )

    def forget(self) -> int:
        """Delete every row of this test user and workspace. Platform spend stays."""
        dynamodb = session().client("dynamodb")
        mine = (self.sub, self.workspace, *self.keys)
        removed = 0
        for page in dynamodb.get_paginator("scan").paginate(TableName=TABLE):
            for item in page["Items"]:
                pk, sk = item["PK"]["S"], item["SK"]["S"]
                if pk.startswith("PLATFORM#"):
                    continue
                if (
                    any(value in pk for value in mine)
                    or pk == f"SESSION#{self.session_hash}"
                    or item.get("tenant_id", {}).get("S") == self.workspace
                ):
                    dynamodb.delete_item(TableName=TABLE, Key={"PK": {"S": pk}, "SK": {"S": sk}})
                    removed += 1
        return removed


def agent_spec(tools: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": "hosted test",
        "instructions": "Use the tool the user asks for, then answer in one short sentence.",
        "model": {"provider": "bedrock", "model_id": MODEL, "inference": {"max_tokens": 600}},
        "limits": {"max_iterations": 4, "max_tokens_per_run": 30000, "timeout_seconds": 900},
        "builtin_tools": ["code_interpreter"],
        "tools": tools,
    }


def publish(user: TestUser, agent: str, revision: int, version: int) -> str:
    http = user.http
    expect(http.post(f"/v1/agents/{agent}/versions", headers={"If-Match": f'"{revision}"'}), 201)
    started = time.monotonic()
    made = expect(http.post(f"/v1/agents/{agent}/deployments", json={"version": version}), 202)
    base = f"/v1/agents/{agent}/deployments/{made['id']}"

    def settled() -> Any:
        found = expect(http.get(base))
        return found if found["state"] not in ("building", "evaluating", "promoting") else None

    found = wait(settled)
    record(
        "hosted_published",
        version=version,
        first_state=made["state"],
        state=found["state"],
        reason=found["reason"],
        seconds=round(time.monotonic() - started, 1),
    )
    if found["state"] != "live":
        raise RuntimeError(f"not live: {found['state']} {found['reason']}")
    return str(made["id"])


def answer(client: httpx2.Client, agent: str, message: str, **more: Any) -> dict[str, Any]:
    body = expect(client.post(f"/v1/agents/{agent}/invoke", json={"message": message, **more}))
    record(
        "hosted_answer",
        status=body["status"],
        stop_reason=body["stop_reason"],
        error=body["error"],
        text=body["text"].strip()[:160],
    )
    if body["status"] != "succeeded":
        raise RuntimeError(f"run {body['status']}: {body['error']}")
    result: dict[str, Any] = body
    return result


def streamed(client: httpx2.Client, agent: str, message: str) -> None:
    started = time.monotonic()
    events: list[str] = []
    comments, first, text = 0, None, ""
    with client.stream(
        "POST",
        f"/v1/agents/{agent}/invoke",
        json={"message": message},
        headers={"Accept": "text/event-stream"},
    ) as response:
        if response.status_code != 200:
            response.read()
            raise RuntimeError(f"{response.status_code} {response.text[:300]}")
        for line in response.iter_lines():
            if first is None and line:
                first = round(time.monotonic() - started, 1)
            if line.startswith(":"):
                comments += 1
            elif line.startswith("event:"):
                events.append(line.split(":", 1)[1].strip())
            elif line.startswith("data:"):
                data = json.loads(line[5:])
                text += data.get("text", "") if data.get("type") == "text_delta" else ""
    record(
        "hosted_stream",
        seconds=round(time.monotonic() - started, 1),
        first_after=first,
        keep_alive_comments=comments,
        events=sorted(set(events)),
        last=events[-1] if events else None,
        text=text.strip()[:160],
    )
    if not events or events[-1] != "done":
        raise RuntimeError(f"the stream ended with {events[-1:]}")


def openapi(operations: tuple[str, ...]) -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "httpbin", "version": "1"},
        "servers": [{"url": "https://httpbin.dev"}],
        "paths": {
            f"/anything/{op}": {
                "get": {"operationId": op, "responses": {"200": {"description": "ok"}}}
            }
            for op in operations
        },
    }


def run(user: TestUser) -> None:
    http = user.http
    ws = f"/v1/workspaces/{user.workspace}"
    step("signed in", lambda: expect(http.get("/v1/me")))
    agent = step(
        "create an agent",
        lambda: expect(http.post("/v1/agents", json=agent_spec([])), 201)["id"],
    )
    if agent is None:
        return
    case = {
        "name": "greets",
        "message": "Say hello.",
        "expect": "Greets the user.",
        "contains": ["hello"],
    }
    step(
        "set a test case",
        lambda: expect(http.put(f"/v1/agents/{agent}/test-cases", json={"cases": [case]})),
    )
    first = step("publish through the queue and worker", lambda: publish(user, agent, 1, 1))
    if first is None:
        return

    def scored() -> None:
        def report() -> Any:
            found = expect(http.get(f"/v1/agents/{agent}/deployments/{first}/report"))
            return found if not found["scores_pending"] else None

        found = wait(report, timeout=600, every=10)
        [result] = found["evaluation"]["cases"]
        record("hosted_score", passed=result["passed"], score=result["score"])

    step("the test case is scored", scored)

    key = step(
        "create an API key",
        lambda: expect(
            http.post(f"{ws}/api-keys", json={"name": "t15b", "agent_ids": [agent]}), 201
        )["key"],
    )
    if key:
        user.keys.append(f"apikey:{key.split('.')[0]}")
    api = httpx2.Client(
        base_url=f"https://{HOST}", headers={"Authorization": f"Bearer {key}"}, timeout=300
    )
    step("an answer in one reply, with the key", lambda: answer(api, agent, "Say hello."))
    step(
        "a stream with a quiet spell",
        lambda: streamed(
            api,
            agent,
            "Use the code interpreter to run exactly this and report the output: "
            "import time; time.sleep(75); print(7*6)",
        ),
    )

    def conversation() -> None:
        chat = expect(http.post(f"/v1/agents/{agent}/conversations"), 201)["id"]
        answer(http, agent, "My favourite colour is teal. Just say OK.", conversation_id=chat)
        found = answer(http, agent, "What is my favourite colour?", conversation_id=chat)
        if "teal" not in found["text"].lower():
            raise RuntimeError("the conversation was not remembered")

    step("a conversation", conversation)

    connectors: list[str] = []

    def connector(body: dict[str, Any]) -> str:
        found = expect(http.post(f"{ws}/connectors", json=body), 201)
        connectors.append(found["id"])
        return str(found["id"])

    keyed = step(
        "connector with a key",
        lambda: connector(
            {
                "name": "t15b api",
                "openapi": openapi(("getAnything", "listItems")),
                "auth": {"location": "header", "parameter_name": "X-Api-Key"},
                "api_key": f"not-a-real-key-{uuid.uuid4().hex}",
            }
        ),
    )
    if keyed:
        step(
            "stop and restore one operation",
            lambda: (
                expect(
                    http.put(f"{ws}/connectors/{keyed}/block", json={"operations": ["listItems"]})
                ),
                expect(http.delete(f"{ws}/connectors/{keyed}/block")),
            ),
        )
    web = step(
        "web connector", lambda: connector({"name": "t15b web", "web_hosts": ["example.com"]})
    )
    knowledge = step(
        "knowledge connector",
        lambda: connector({"name": "t15b handbook", "knowledge": True}),
    )
    if knowledge:
        documents = f"{ws}/connectors/{knowledge}/documents"

        def upload() -> None:
            text = "Staff get 23 days of leave. The codeword is MARMOT-42. Café — नमस्ते."
            expect(
                http.put(
                    f"{documents}/leave%20policy.md",
                    content=text.encode(),
                    headers={"Content-Type": "application/octet-stream"},
                )
            )

            def indexed() -> Any:
                found = expect(http.get(documents))["documents"]
                return found if all(d["status"] == "INDEXED" for d in found) else None

            wait(indexed, timeout=600, every=10)

        step("upload and index a document", upload)

        def too_large() -> None:
            sent = http.put(
                f"{documents}/big.pdf",
                content=b"%PDF-" + bytes(4 * 1024 * 1024),
                headers={"Content-Type": "application/octet-stream"},
            )
            record("hosted_too_large", status=sent.status_code, answer=sent.text[:120])
            if sent.status_code != 413:
                raise RuntimeError(f"expected 413, got {sent.status_code}")

        step("an oversized upload is refused", too_large)

    tools: list[dict[str, Any]] = []
    if keyed:
        tools.append({"connector_id": keyed, "operations": ["getAnything"]})
    if web:
        tools.append({"connector_id": web, "operations": ["fetch"]})
    if knowledge:
        tools.append({"connector_id": knowledge, "operations": ["Retrieve"]})

    def second_version() -> None:
        found = expect(
            http.put(f"/v1/agents/{agent}", json=agent_spec(tools), headers={"If-Match": '"1"'})
        )
        expect(http.put(f"/v1/agents/{agent}/test-cases", json={"cases": []}))
        publish(user, agent, found["revision"], 2)

    step("publish a second version with tools", second_version)
    step("web tool", lambda: answer(api, agent, "Fetch https://example.com/ and give the title."))
    step("API tool", lambda: answer(api, agent, "Call getAnything once and say what URL it saw."))
    step(
        "knowledge tool", lambda: answer(api, agent, "Search the documents: what is the codeword?")
    )

    def drift() -> None:
        found = expect(http.get(f"/v1/agents/{agent}/drift"))
        record("hosted_drift", findings=[f["resource"] for f in found["findings"]])

    step("drift check by the API", drift)

    def daily() -> None:
        sent = (
            session()
            .client("lambda")
            .invoke(FunctionName="cordin-dev-worker", Payload=b'{"task": "daily_check"}')
        )
        body = sent["Payload"].read().decode()
        record("hosted_daily_check", error=sent.get("FunctionError"), result=body[:200])
        if sent.get("FunctionError") or json.loads(body) != {"findings": 0}:
            raise RuntimeError("the daily check found something or failed")

    step("daily check by the worker", daily)

    def rate_limit() -> None:
        def call(_: int) -> int:
            return httpx2.get(f"https://{HOST}/health", timeout=60).status_code

        with ThreadPoolExecutor(max_workers=30) as pool:
            codes = list(pool.map(call, range(120)))
        record(
            "hosted_rate_limit", sent=len(codes), by_status={c: codes.count(c) for c in set(codes)}
        )

    step("rate limit", rate_limit)
    time.sleep(10)

    step("delete the agent", lambda: expect(http.delete(f"/v1/agents/{agent}"), 204))

    def cleaned_up() -> None:
        control = session().client("bedrock-agentcore-control")
        wait(lambda: not control.list_harnesses().get("harnesses", []), timeout=900, every=15)

    step("the worker removes its harnesses", cleaned_up)
    for connector_id in connectors:
        step(
            "delete a connector",
            lambda c=connector_id: expect(http.delete(f"{ws}/connectors/{c}"), 204),
        )


def cmd_run(_: argparse.Namespace) -> None:
    account_id()  # cached, for redacting the results
    record("hosted_dns", public=point_the_name_at_aws())
    user = TestUser()
    try:
        run(user)
    finally:
        step("remove the test user's rows", lambda: record("hosted_rows", removed=user.forget()))
    print(json.dumps({"done": True, "failed": FAILURES}))
    sys.exit(1 if FAILURES else 0)


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_subparsers(dest="cmd", required=True).add_parser("run").set_defaults(fn=cmd_run)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
