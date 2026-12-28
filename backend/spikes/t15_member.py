"""Task 15 live test: per-user tools with the workspace claim.

Runs the backend under its own role on localhost:8000 and waits for you to sign in once in
a browser. It then publishes an agent with the GitHub connector in your workspace, runs it
with your token, and checks that the same harness refuses a token issued for another
workspace and one without the claim. It records no name, email, answer or token.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t15_member.py run
"""

import argparse
import asyncio
import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Final

import boto3
import jwt
import uvicorn
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, single_instance_lock
from t15_product import BACKEND_PROFILE, settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.catalog import GITHUB
from cordin.domain.lifecycle import DeploymentState
from cordin.domain.workspaces import Role
from cordin.integrations.agentcore import bearer_client_factory
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import create_app
from cordin.repositories.table import create_table
from cordin.runners.events import ConsentRequired, RunError, TextDelta, ToolCall, ToolResult

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
PORT: Final = 8000


def say(text: str) -> None:
    print(f">>> {text}", flush=True)


def signed_in(db: Any, table: str, timeout: int = 1800) -> str:
    """The hash of the session the browser sign-in created."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = db.scan(
            TableName=table,
            FilterExpression="SK = :s",
            ExpressionAttributeValues={":s": {"S": "SESSION"}},
        )["Items"]  # the local test table only; the product never scans
        if found:
            return str(found[0]["PK"]["S"]).removeprefix("SESSION#")
        time.sleep(3)
    raise TimeoutError("nobody signed in")


def run(cfg: Settings) -> None:
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)
    app = create_app(cfg)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)
    )
    threading.Thread(target=server.run, daemon=True).start()
    say(f"Open http://localhost:{PORT}/auth/login?return_to=/docs and sign in.")
    session_hash = signed_in(db, cfg.dynamodb_table)
    say("Signed in. Publishing a GitHub agent (about 5 minutes).")
    auth = app.state.auth
    sessions = auth._sessions
    publishing = app.state.publishing
    first = sessions.get(session_hash)
    ws, user = first.tenant_id, first.user_sub
    record(
        "member_sign_in",
        google=first.username.lower().startswith("google_"),
        plain_token_has_claim="cordin_workspace"
        in jwt.decode(first.access_token, options={"verify_signature": False}),
    )
    app.state.catalog.enable(ws, GITHUB.id, actor=user)
    agent = app.state.agent_repository.create(
        ws,
        AgentSpec.model_validate(
            {
                "name": "my github",
                "instructions": "Use the GitHub tool to answer. Answer in one sentence.",
                "model": {"provider": "bedrock", "model_id": "us.amazon.nova-2-lite-v1:0"},
                "tools": [{"catalog": GITHUB.id, "operations": ["getAuthenticatedUser"]}],
            }
        ),
    )
    try:
        publishing.create_version(ws, agent.id, expected_revision=1, actor=user)
        d = publishing.publish(ws, agent.id, 1, actor=user)
        deadline = time.monotonic() + 900
        while app.state.lifecycle.deployment(ws, agent.id, d.id).state not in (
            DeploymentState.LIVE,
            DeploymentState.BUILD_FAILED,
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("publishing")
            time.sleep(3)
        deployment = app.state.lifecycle.deployment(ws, agent.id, d.id)
        record("member_published", state=deployment.state.value)
        manifest = deployment.manifest
        assert manifest is not None  # noqa: S101 (narrows the type)

        def token_for(workspace: str) -> str:
            return str(auth.workspace_access_token(sessions.get(session_hash), workspace))

        async def ask() -> tuple[bool, str | None]:
            prepared = await app.state.run_service.prepare_invoke(
                ws, user, agent.id, lambda: token_for(ws), as_member=True
            )
            called, results, length, error, portal = [], [], 0, None, None
            started = time.monotonic()
            async for event in app.state.run_service.stream(
                prepared, "What is my GitHub login name?"
            ):
                if isinstance(event, ToolCall):
                    called.append(event.name.split("___")[-1])
                elif isinstance(event, ToolResult):
                    results.append(event.status)
                elif isinstance(event, ConsentRequired):
                    portal = event.url
                elif isinstance(event, TextDelta):
                    length += len(event.text)
                elif isinstance(event, RunError):
                    error = event.code
            claim = jwt.decode(token_for(ws), options={"verify_signature": False}).get(
                "cordin_workspace"
            )
            record(
                "member_run",
                claim_is_this_workspace=claim == ws,
                tools=called,
                tool_results=results,
                answer_characters=length,
                consent_required=portal is not None,
                error=error,
                seconds=round(time.monotonic() - started, 1),
            )
            return results == ["success"] and error is None, portal

        worked, portal = asyncio.run(ask())
        for _ in range(15):
            if worked or portal is None:
                break
            say(f"Connect GitHub here, signed in as the same account: {portal}")
            time.sleep(60)
            worked, portal = asyncio.run(ask())
        say("Member run finished. Checking that other tokens are refused.")

        def direct(label: str, token: str) -> None:
            client = bearer_client_factory(cfg.aws_region)(token)
            answered, error = False, None
            try:
                stream = client.invoke_harness(
                    harnessArn=manifest.harness_arn,
                    qualifier="DEFAULT",
                    runtimeSessionId=f"t15-{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}",
                    messages=[{"role": "user", "content": [{"text": "Say hello."}]}],
                )["stream"]
                for event in stream:
                    answered = answered or "contentBlockDelta" in event
            except ClientError as exc:
                error = exc.response["Error"]["Code"]
            record(label, answered=answered, error=error)

        other = app.state.workspaces.create(user, None, "t15 other").id
        direct("member_token_other_workspace", token_for(other))
        direct("member_token_without_claim", first.access_token)
        direct("member_token_this_workspace", token_for(ws))
    finally:
        publishing.delete_agent(ws, agent.id, actor=user, role=Role.OWNER)
        deadline = time.monotonic() + 600
        while [j for j in app.state.lifecycle.pending_jobs() if j.agent_id == agent.id]:
            if time.monotonic() > deadline:
                break
            time.sleep(5)
        app.state.catalog.disable(ws, GITHUB.id, actor=user)
        server.should_exit = True
    say("DONE")


def cmd_run(_: argparse.Namespace) -> None:
    if os.environ.get("AWS_PROFILE") != "cordin-dev":
        sys.exit("run with AWS_PROFILE=cordin-dev; the script switches to the backend role")
    account_id()  # read and cached with the owner's profile, for redacting the results
    boto3.session.Session(profile_name="cordin-dev", region_name=REGION).client(
        "sts"
    ).get_caller_identity()
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}")
        os.environ["AWS_PROFILE"] = BACKEND_PROFILE
        run(cfg.model_copy(update={"dynamodb_table": "cordin-t15m"}))
    finally:
        local.stop()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
