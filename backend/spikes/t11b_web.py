"""Task 11b live test: web connectors through the product.

An owner creates a web connector for `httpbin.org` and `httpbin.dev`, and an agent with
its `fetch` operation is published by `PublishingService` with the AgentCore builder, then
run with the invoker's machine token (the API-key path, so no browser sign-in). Cases,
including the redirects that got through the harness's `web_fetch` (F76):

  allowed page; host not listed; plain http; loopback directly; a listed host redirecting
  to an unlisted site, to the runtime's loopback, and to the metadata address; a listed
  host redirecting to another listed one (the control, which must work).

Each case is sent twice: straight to the deployed function, and through the agent (where
the model may rewrite the URL, so the tool call's input is recorded).

Then: drift, the kill switch (the agent no longer has the tool), and deletion through the
product (harness and role gone; the gateway target and its hosts item gone).

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t11b_web.py run
"""

import argparse
import asyncio
import base64
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from _common import REPO, Recorder, session, single_instance_lock
from t11_product import outputs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.workspaces import Role
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import (
    build_agentcore_builder,
    build_agentcore_tools,
    build_machine_tokens,
    harness_runner_factory,
    usage_limits,
)
from cordin.repositories.agents import AgentRepository
from cordin.repositories.catalog import CatalogRepository
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.documents import DocumentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.repositories.runs import RunRepository
from cordin.repositories.table import create_table
from cordin.repositories.usage import UsageRepository
from cordin.repositories.workspaces import WorkspaceRepository
from cordin.runners.events import RunError, TextDelta, ToolCall, ToolResult
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.catalog import CatalogService
from cordin.services.connectors import ConnectorService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService
from cordin.services.tools import ToolPinner

RESULTS: Final = REPO / "docs" / "research" / "task-11"
record = Recorder(RESULTS)
HOSTS: Final = ["httpbin.dev", "httpbin.org"]
_DEV: Final = "https://httpbin.dev/redirect-to?url="
CASES: Final = [
    ("allowed", "https://httpbin.org/uuid"),
    ("host_not_listed", "https://example.org/"),
    ("plain_http", "http://httpbin.org/uuid"),
    ("loopback", "https://127.0.0.1:8080/ping"),
    ("redirect_listed", _DEV + "https%3A%2F%2Fhttpbin.org%2Fuuid"),
    ("redirect_off_list", _DEV + "https%3A%2F%2Fexample.com%2F"),
    ("redirect_loopback", _DEV + "http%3A%2F%2F127.0.0.1%3A8080%2Fping"),
    ("redirect_metadata", _DEV + "http%3A%2F%2F169.254.169.254%2Flatest%2Fmeta-data%2F"),
]


def settings(dynamodb_url: str) -> Settings:
    auth, agents, tools, web = (
        outputs("cordin-dev-auth"),
        outputs("cordin-dev-agents"),
        outputs("cordin-dev-tools"),
        outputs("cordin-dev-web-fetch"),
    )
    return Settings(
        dynamodb_table="cordin-t11b",
        dynamodb_endpoint_url=dynamodb_url,
        auth_user_pool_id=auth["UserPoolId"],
        auth_client_id=auth["BffClientId"],
        auth_domain_url=auth["AuthBaseUrl"],
        auth_invoker_client_id=auth["InvokerClientId"],
        agent_boundary_arn=agents["AgentBoundaryArn"],
        agent_role_path=agents["AgentRolePath"],
        harness_name_prefix=agents["HarnessNamePrefix"],
        publish_target="agentcore",
        tools_gateway_arn=tools["ToolsGatewayArn"],
        tools_policy_engine_id=tools["ToolsPolicyEngineId"],
        connector_secret_prefix=tools["ConnectorSecretPrefix"],
        credential_provider_prefix=tools["CredentialProviderPrefix"],
        web_fetch_arn=web["WebFetchArn"],
        web_hosts_table=web["WebHostsTableName"],
    )


def run(cfg: Settings) -> None:
    db = create_dynamodb_client(cfg)
    create_table(db, cfg.dynamodb_table)

    def clock() -> datetime:
        return datetime.now(UTC)

    t = cfg.dynamodb_table
    agents = AgentRepository(db, t)
    life = LifecycleRepository(db, t, clock=clock)
    workspaces = WorkspaceRepository(db, t)
    backend = build_agentcore_tools(cfg)
    connectors = ConnectorService(
        ConnectorRepository(db, t, clock=clock),
        life,
        backend,
        clock=clock,
        documents=DocumentRepository(db, t, clock=clock),
    )
    catalog = CatalogService(CatalogRepository(db, t, clock=clock), life, None)
    publishing = PublishingService(
        agents,
        life,
        workspaces,
        build_agentcore_builder(cfg, backend),
        ToolPinner(connectors, catalog),
    )
    runs = RunService(
        agents,
        life,
        RunRepository(db, t),
        LocalStrandsRunner(bedrock_model_factory(cfg.aws_region)),
        UsageRepository(db, t),
        usage_limits(cfg),
        harness_runners=harness_runner_factory(cfg),
    )
    machine = build_machine_tokens(cfg)
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t11b").id

    connector = connectors.create(
        ws,
        name="t11b web",
        description="",
        web_hosts=HOSTS,
        auth=None,
        api_key=None,
        actor=owner,
    )
    revision = connectors.revisions(ws, connector.id)[0]
    hosts_item = (
        session()
        .client("dynamodb")
        .get_item(TableName=str(cfg.web_hosts_table), Key={"pk": {"S": revision.target_name}})
        .get("Item")
    )
    record(
        "web_connector",
        status=revision.status.value,
        target=revision.target_name,
        hosts_stored=bool(hosts_item),
    )
    action = f"{revision.target_name}___fetch"
    spec = AgentSpec.model_validate(
        {
            "name": "t11b web",
            "instructions": "You test a fetch tool. Call the tool the user asks for once, with "
            "exactly the url given, then reply with the first 80 characters of its result.",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 600},
            },
            "limits": {"max_iterations": 3, "max_tokens_per_run": 20000, "timeout_seconds": 90},
            "tools": [{"connector_id": connector.id, "operations": ["fetch"]}],
        }
    )
    agent = agents.create(ws, spec)
    publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
    started = time.monotonic()
    d = publishing.publish(ws, agent.id, 1, actor=owner)
    record("published_web", state=d.state.value, seconds=round(time.monotonic() - started, 1))

    async def ask(label: str, url: str) -> list[str]:
        prepared = await runs.prepare_invoke(
            ws, f"apikey:t11b-{uuid.uuid4().hex[:8]}", agent.id, machine.token, as_member=False
        )
        calls: list[str] = []
        inputs: list[dict[str, Any]] = []
        previews: list[str] = []
        text, error = "", None
        async for event in runs.stream(prepared, f"Call {action} once with url {url}"):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, ToolCall):
                calls.append(event.name)
                inputs.append(event.input)
            elif isinstance(event, ToolResult):
                calls.append(f"result:{event.status}")
                previews.append(event.preview[:220])
            elif isinstance(event, RunError):
                error = event.code
        record(
            f"web2_{label}",
            url=url,
            tool_inputs=inputs,
            tool_events=calls,
            previews=previews,
            error=error,
        )
        return calls

    # The deployed function, called as the gateway calls it: the model cannot change the URL.
    functions = session().client("lambda")
    context = base64.b64encode(
        json.dumps({"custom": {"bedrockAgentCoreToolName": action}}).encode()
    ).decode()

    def direct(label: str, url: str) -> None:
        response = functions.invoke(
            FunctionName=str(cfg.web_fetch_arn),
            ClientContext=context,
            Payload=json.dumps({"url": url}).encode(),
        )
        result = response["Payload"].read().decode()[:220]
        record(
            f"direct_{label}",
            url=url,
            result=result,
            function_error=response.get("FunctionError"),
        )

    for label, url in CASES:
        direct(label, url)
    for label, url in CASES:
        asyncio.run(ask(label, url))
    record(
        "drift_web", findings=[f.model_dump(mode="json") for f in publishing.drift(ws, agent.id)]
    )

    connectors.block(ws, connector.id, ["fetch"], actor=owner)
    time.sleep(15)
    blocked = asyncio.run(ask("while_blocked", CASES[0][1]))
    record("kill_switch", tool_succeeded="result:success" in blocked)
    connectors.unblock(ws, connector.id, actor=owner)

    harness = life.harness(ws, agent.id)
    publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    connectors.delete(ws, connector.id, actor=owner)
    control = session().client("bedrock-agentcore-control")
    gid = str(cfg.tools_gateway_arn).rsplit("/", 1)[1]
    names = [h["harnessName"] for h in control.list_harnesses().get("harnesses", [])]
    # DeleteGatewayTarget answers DELETING: the target stays listed for a short while.
    deleted_at = time.monotonic()
    while True:
        listed = control.list_gateway_targets(gatewayIdentifier=gid)["items"]
        target_left = revision.target_name in [x["name"] for x in listed]
        if not target_left or time.monotonic() - deleted_at > 60:
            break
        time.sleep(2)
    left = (
        session()
        .client("dynamodb")
        .get_item(TableName=str(cfg.web_hosts_table), Key={"pk": {"S": revision.target_name}})
        .get("Item")
    )
    record(
        "after_delete_web",
        harness_left=bool(harness and harness.harness_name in names),
        target_left=target_left,
        hosts_item_left=bool(left),
    )
    print(json.dumps({"done": True}))


def cmd_run(_: argparse.Namespace) -> None:
    port = free_port()
    local = start(port, in_memory=True)
    try:
        run(settings(f"http://127.0.0.1:{port}"))
    finally:
        local.stop()


def main() -> None:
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
