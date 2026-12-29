"""Task 16 live test: run history on the hosted API.

Publishes one agent that records runs, then checks the list, what a run said (including a
tool call made by the harness), the API key case, and that deleting a conversation and the
agent removes the text. Removes what it made.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python -u spikes/t16_history.py run    # about 10 minutes
"""

import argparse
import json
import sys
from typing import Any, Final

import httpx2

import t15b_live as hosted
from _common import REPO, Recorder, account_id, session, single_instance_lock

RESULTS: Final = REPO / "docs" / "research" / "task-16"
record = Recorder(RESULTS)
hosted.record = record  # the shared steps write to this task's results


def rows_of_text(user: hosted.TestUser) -> int:
    dynamodb = session().client("dynamodb")
    return sum(
        item["PK"]["S"].startswith(f"TENANT#{user.workspace}#RUNTEXT#")
        for page in dynamodb.get_paginator("scan").paginate(TableName=hosted.TABLE)
        for item in page["Items"]
    )


def shown(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "message": body["message"][:80],
        "answer": body["answer"].strip()[:120],
        "tools": [
            {"name": t["name"], "status": t["status"], "result": t["result"][:60]}
            for t in body["tools"]
        ],
    }


def run(user: hosted.TestUser) -> None:
    http, expect, step = user.http, hosted.expect, hosted.step
    spec = {**hosted.agent_spec([]), "record_runs": True}
    agent = step(
        "create an agent that records runs",
        lambda: expect(http.post("/v1/agents", json=spec), 201)["id"],
    )
    if agent is None or step("publish", lambda: hosted.publish(user, agent, 1, 1)) is None:
        return
    key = step(
        "create an API key",
        lambda: expect(
            http.post(
                f"/v1/workspaces/{user.workspace}/api-keys",
                json={"name": "t16", "agent_ids": [agent]},
            ),
            201,
        )["key"],
    )
    if key:
        user.keys.append(f"apikey:{key.split('.')[0]}")
    api = httpx2.Client(
        base_url=f"https://{hosted.HOST}",
        headers={"Authorization": f"Bearer {key}"},
        timeout=300,
    )
    message = "Use the code interpreter to compute 37 * 91, then give the number."

    def with_a_tool() -> str:
        run_id = str(hosted.answer(http, agent, message)["run_id"])
        body = expect(http.get(f"/v1/runs/{run_id}/transcript"))
        record("history_text", **shown(body))
        if body["message"] != message or "3367" not in body["answer"].replace(",", ""):
            raise RuntimeError("the text kept is not the run's")
        if not body["tools"] or body["tools"][0]["status"] != "success":
            raise RuntimeError("the tool call was not kept")
        return run_id

    step("a run keeps its text and tool call", with_a_tool)

    def by_key() -> None:
        run_id = hosted.answer(api, agent, "Say hello.")["run_id"]
        body = expect(http.get(f"/v1/runs/{run_id}/transcript"))
        refused = api.get(f"/v1/runs/{run_id}/transcript").status_code
        record("history_key_run", owner_reads=bool(body["answer"]), key_gets=refused)
        if refused != 401:
            raise RuntimeError(f"an API key got {refused}")

    step("the owner reads an API key's run, the key cannot", by_key)

    def listed() -> None:
        first = expect(http.get(f"/v1/agents/{agent}/runs", params={"limit": 1}))
        rest = expect(
            http.get(
                f"/v1/agents/{agent}/runs",
                params={"limit": 10, "cursor": first["next_cursor"]},
            )
        )
        runs = first["items"] + rest["items"]
        record(
            "history_list",
            count=len(runs),
            newest_first=[r["started_at"] for r in runs]
            == sorted((r["started_at"] for r in runs), reverse=True),
            statuses=sorted({r["status"] for r in runs}),
        )
        if len(runs) != 2:
            raise RuntimeError(f"listed {len(runs)} runs")

    step("list the agent's runs in pages", listed)

    def conversation() -> None:
        chat = expect(http.post(f"/v1/agents/{agent}/conversations"), 201)["id"]
        run_id = hosted.answer(http, agent, "Say OK.", conversation_id=chat)["run_id"]
        expect(http.get(f"/v1/runs/{run_id}/transcript"))
        expect(http.delete(f"/v1/agents/{agent}/conversations/{chat}"), 204)
        after = http.get(f"/v1/runs/{run_id}/transcript")
        record("history_conversation_deleted", transcript_status=after.status_code)
        if after.status_code != 404:
            raise RuntimeError("the text outlived its conversation")

    step("deleting a conversation removes its text", conversation)

    def delete_agent() -> None:
        before = rows_of_text(user)
        expect(http.delete(f"/v1/agents/{agent}"), 204)
        after = rows_of_text(user)
        record("history_agent_deleted", rows_before=before, rows_after=after)
        if not before or after:
            raise RuntimeError("the agent's run text was not removed")

    step("deleting the agent removes its text", delete_agent)
    control = session().client("bedrock-agentcore-control")
    step(
        "the worker removes its harness",
        lambda: hosted.wait(
            lambda: not control.list_harnesses().get("harnesses", []), timeout=900, every=15
        ),
    )


def cmd_run(_: argparse.Namespace) -> None:
    account_id()  # cached, for redacting the results
    record("history_dns", public=hosted.point_the_name_at_aws())
    user = hosted.TestUser()
    try:
        run(user)
    finally:
        hosted.step(
            "remove the test user's rows", lambda: record("history_rows", removed=user.forget())
        )
    print(json.dumps({"done": True, "failed": hosted.FAILURES}))
    sys.exit(1 if hosted.FAILURES else 0)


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
