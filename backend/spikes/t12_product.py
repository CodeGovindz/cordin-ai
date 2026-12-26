"""Task 12 live test: knowledge connectors through the product.

An owner creates a knowledge connector, uploads a Markdown and a PDF file, and publishes an
agent with its `Retrieve` operation. The agent is run with the invoker's machine token (the
API-key path, so no browser sign-in). Cases: it answers from each file; results carry only
passages and file names; a search is charged; drift is clean; a deleted document is no
longer found; the kill switch removes the tool; deleting the agent and connector removes
the harness, the gateway target and the knowledge base.

Cordin's records live in an in-memory DynamoDB Local; nothing is left in it.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t12_product.py run
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from _common import REPO, Recorder, account_id, session, single_instance_lock
from t11_product import outputs
from t12_knowledge import pdf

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
from cordin.runners.events import Done, RunError, TextDelta, ToolCall, ToolResult, Usage
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from cordin.services.catalog import CatalogService
from cordin.services.connectors import ConnectorService
from cordin.services.documents import DocumentService
from cordin.services.publishing import PublishingService
from cordin.services.runs import RunService
from cordin.services.tools import ToolPinner

RESULTS: Final = REPO / "docs" / "research" / "task-12"
record = Recorder(RESULTS)
LEAVE: Final = "Full-time staff get 23 days of annual leave. The leave codeword is MARMOT-42."
PARKING: Final = "Visitors park on level 3. The parking codeword is HERON-77."


def settings(dynamodb_url: str) -> Settings:
    auth, agents, tools = (
        outputs("cordin-dev-auth"),
        outputs("cordin-dev-agents"),
        outputs("cordin-dev-tools"),
    )
    return Settings(
        dynamodb_table="cordin-t12",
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
        knowledge_role_arn=tools["KnowledgeRoleArn"],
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
    records = ConnectorRepository(db, t, clock=clock)
    stored = DocumentRepository(db, t, clock=clock)
    connectors = ConnectorService(records, life, backend, clock=clock, documents=stored)
    documents = DocumentService(records, stored, backend.knowledge, clock=clock)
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
    control = session().client("bedrock-agentcore-control")
    owner = str(uuid.uuid4())
    ws = workspaces.create(owner, None, "t12").id

    started = time.monotonic()
    connector = connectors.create(
        ws,
        name="Office handbook",
        description="Leave and parking rules",
        knowledge=True,
        auth=None,
        api_key=None,
        actor=owner,
    )
    revision = connectors.revisions(ws, connector.id)[0]
    kb_id = str(records.get(ws, connector.id).knowledge_base_id)
    record(
        "product_connector",
        status=revision.status.value,
        seconds=round(time.monotonic() - started, 1),
    )

    documents.upload(ws, connector.id, "leave.md", LEAVE.encode(), actor=owner)
    documents.upload(ws, connector.id, "parking.pdf", pdf(PARKING), actor=owner)
    started = time.monotonic()
    while True:
        statuses = {d.name: status for d, status in documents.list(ws, connector.id)}
        if all(s in ("INDEXED", "FAILED") for s in statuses.values()):
            break
        if time.monotonic() - started > 600:
            break
        time.sleep(5)
    record(
        "product_indexed",
        statuses=statuses,
        seconds=round(time.monotonic() - started, 1),
        workspace_bytes=documents.stored_bytes(ws),
    )

    action = f"{revision.target_name}___Retrieve"
    spec = AgentSpec.model_validate(
        {
            "name": "handbook",
            "instructions": "Answer only from the documents. Search them once, then answer in one "
            "sentence, including any codeword you find.",
            "model": {
                "provider": "bedrock",
                "model_id": "us.amazon.nova-2-lite-v1:0",
                "inference": {"max_tokens": 600},
            },
            "limits": {"max_iterations": 3, "max_tokens_per_run": 20000, "timeout_seconds": 90},
            "tools": [{"connector_id": connector.id, "operations": ["Retrieve"]}],
        }
    )
    agent = agents.create(ws, spec)
    publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
    started = time.monotonic()
    d = publishing.publish(ws, agent.id, 1, actor=owner)
    record(
        "product_published",
        state=d.state.value,
        reason=d.reason,
        seconds=round(time.monotonic() - started, 1),
    )

    async def ask(label: str, question: str) -> None:
        prepared = await runs.prepare_invoke(
            ws, f"apikey:t12-{uuid.uuid4().hex[:8]}", agent.id, machine.token, as_member=False
        )
        calls: list[str] = []
        previews: list[str] = []
        text, error, tokens = "", None, None
        async for event in runs.stream(prepared, question):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, ToolCall):
                calls.append(event.name)
            elif isinstance(event, ToolResult):
                calls.append(f"result:{event.status}")
                previews.append(event.preview[:400])
            elif isinstance(event, Usage):
                tokens = (event.input_tokens, event.output_tokens)
            elif isinstance(event, RunError):
                error = event.code
            elif isinstance(event, Done):
                pass
        done = RunRepository(db, t).get(ws, prepared.run.id)
        shown = " ".join(previews)
        record(
            label,
            reply=text.strip()[:200],
            tool_events=calls,
            previews=previews,
            error=error,
            tokens=tokens,
            cost_micro_usd=done.cost_micro_usd,
            searches=calls.count(action),
            leaks=[
                name
                for name, value in (("account", account_id()), ("arn", "arn:"), ("kb", kb_id))
                if value in shown or value in text
            ],
        )

    asyncio.run(ask("product_leave", "How many days of annual leave do staff get?"))
    asyncio.run(ask("product_parking", "Where do visitors park?"))
    record(
        "product_drift",
        findings=[f.model_dump(mode="json") for f in publishing.drift(ws, agent.id)],
    )

    documents.delete(ws, connector.id, "leave.md", actor=owner)
    time.sleep(15)
    asyncio.run(ask("product_after_delete", "How many days of annual leave do staff get?"))

    connectors.block(ws, connector.id, ["Retrieve"], actor=owner)
    time.sleep(15)
    asyncio.run(ask("product_while_blocked", "Where do visitors park?"))
    connectors.unblock(ws, connector.id, actor=owner)

    publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
    connectors.delete(ws, connector.id, actor=owner)
    agent_api = session().client("bedrock-agent")
    gateway_id = str(cfg.tools_gateway_arn).rsplit("/", 1)[1]
    started = time.monotonic()
    while True:
        kbs = [k["name"] for k in agent_api.list_knowledge_bases()["knowledgeBaseSummaries"]]
        targets = control.list_gateway_targets(gatewayIdentifier=gateway_id)["items"]
        left = {
            "knowledge_bases": len(kbs),
            "targets": [x["name"] for x in targets if x["name"] == revision.target_name],
        }
        if not (left["knowledge_bases"] or left["targets"]) or time.monotonic() - started > 600:
            break
        time.sleep(15)
    record(
        "product_deleted",
        harnesses=len(control.list_harnesses().get("harnesses", [])),
        workspace_bytes=documents.stored_bytes(ws),
        seconds=round(time.monotonic() - started, 1),
        **left,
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
