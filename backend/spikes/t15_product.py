"""Task 15 live test: the whole backend under its own role.

Settings are read with your own profile; the app then runs as `cordin-dev-backend`, so any
AWS call the role does not allow fails here. It creates every kind of connector, publishes
agents (one with a per-user connector), runs them, uses memory and test cases, checks what
the role is refused, and deletes what it created.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t15_product.py run
    uv run python spikes/t15_product.py score   # only the scoring path

The `cordin-dev-backend` profile assumes the role (see the Task 15 runbook).
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import boto3
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dynamodb_local import free_port, start

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.catalog import GITHUB
from cordin.domain.connectors import ApiKeyAuth, CredentialLocation
from cordin.domain.evaluation import EvalCase
from cordin.domain.lifecycle import DeploymentState
from cordin.domain.workspaces import Role
from cordin.integrations.cognito_admin import DirectoryError, UserNotFoundError
from cordin.integrations.dynamodb import create_dynamodb_client
from cordin.main import create_app
from cordin.repositories.table import create_table
from cordin.runners.events import RunError, TextDelta, ToolCall

RESULTS: Final = REPO / "docs" / "research" / "task-15"
record = Recorder(RESULTS)
BACKEND_PROFILE: Final = "cordin-dev-backend"
MODEL: Final = "us.amazon.nova-2-lite-v1:0"


def outputs(stack: str) -> dict[str, str]:
    found = session().client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in found["Outputs"]}


def settings(dynamodb_url: str) -> Settings:
    auth, agents, tools, hook, web, memory, user, filters = (
        outputs(f"cordin-dev-{name}")
        for name in (
            "auth",
            "agents",
            "tools",
            "tool-hook",
            "web-fetch",
            "memory",
            "user-tools",
            "tool-filter",
        )
    )
    return Settings(
        dynamodb_table="cordin-t15",
        dynamodb_endpoint_url=dynamodb_url,
        auth_user_pool_id=auth["UserPoolId"],
        auth_client_id=auth["BffClientId"],
        auth_domain_url=auth["AuthBaseUrl"],
        auth_google_enabled=True,
        agent_boundary_arn=agents["AgentBoundaryArn"],
        agent_role_path=agents["AgentRolePath"],
        harness_name_prefix=agents["HarnessNamePrefix"],
        publish_target="agentcore",
        tools_gateway_arn=tools["ToolsGatewayArn"],
        tools_policy_engine_id=tools["ToolsPolicyEngineId"],
        connector_secret_prefix=tools["ConnectorSecretPrefix"],
        credential_provider_prefix=tools["CredentialProviderPrefix"],
        knowledge_role_arn=tools["KnowledgeRoleArn"],
        tool_hook_arn=hook["ToolHookArn"],
        tool_rules_table=hook["ToolRulesTableName"],
        web_fetch_arn=web["WebFetchArn"],
        web_hosts_table=web["WebHostsTableName"],
        memory_id=memory["MemoryId"],
        user_tools_gateway_arn=user["UserToolsGatewayArn"],
        exchange_provider_arn=user["ExchangeProviderArn"],
        exchange_secret_arn=user["ExchangeSecretArn"],
        consent_portal_url=user["ConsentPortalUrl"],
        github_provider_arn=user["GithubProviderArn"],
        reconnect_table=filters["ReconnectTableName"],
    )


def step(name: str, action: Callable[[], Any]) -> Any:
    """Record the outcome and go on, so that one run finds every missing permission."""
    started = time.monotonic()
    try:
        found = action()
    except Exception as exc:  # noqa: BLE001 (the report is the point)
        record(
            "role_step",
            step=name,
            ok=False,
            error=type(exc).__name__,
            message=str(exc)[:400],
        )
        return None
    record("role_step", step=name, ok=True, seconds=round(time.monotonic() - started, 1))
    return found


def wait(done: Callable[[], bool], timeout: int = 900) -> None:
    started = time.monotonic()
    while not done():
        if time.monotonic() - started > timeout:
            raise TimeoutError("gave up waiting")
        time.sleep(3)


def refused(action: Callable[[], Any]) -> str:
    """The error code AWS answered with; 'ALLOWED' if it did not refuse."""
    try:
        action()
    except ClientError as exc:
        return str(exc.response["Error"]["Code"])
    return "ALLOWED"


def run(cfg: Settings, admin: Any) -> None:
    """`admin` is a session of the owner's profile, for checks the role may not do."""
    create_table(create_dynamodb_client(cfg), cfg.dynamodb_table)
    app = create_app(cfg)
    record("role_identity", arn=session().client("sts").get_caller_identity()["Arn"].split(":")[-1])
    publishing = app.state.publishing
    lifecycle = app.state.lifecycle
    connectors = app.state.connectors
    documents = app.state.documents
    catalog = app.state.catalog
    runs = app.state.run_service
    directory = app.state.auth._directory
    owner = str(uuid.uuid4())
    ws = app.state.workspaces.create(owner, None, "t15").id
    app.state.job_runner.start()
    made_agents: list[str] = []
    made_connectors: list[str] = []

    def cognito_calls() -> None:
        ghost = f"t15-{uuid.uuid4().hex}"
        answers: dict[str, str] = {}
        for label, action in (
            ("get", lambda: directory.get_user(ghost)),
            ("delete", lambda: directory.delete_user(ghost)),
            ("link", lambda: directory.link_provider(ghost, "Google", "0")),
            ("unlink", lambda: directory.unlink_provider("Google", "0")),
            ("attributes", lambda: directory.delete_attributes(ghost, ["name"])),
        ):
            try:
                action()
                answers[label] = "done"
            except UserNotFoundError:
                answers[label] = "UserNotFoundException"
            except DirectoryError as exc:
                answers[label] = str(exc)
        record("role_cognito", **answers)
        if "AccessDeniedException" in answers.values():
            raise PermissionError("a Cognito call was denied")

    step("cognito", cognito_calls)
    step("reconnect table", lambda: app.state.reconnect.request(owner, GITHUB.id))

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

    def api_connector() -> str:
        found = connectors.create(
            ws,
            name="t15 api",
            description="",
            document=openapi(("getAnything",)),
            auth=ApiKeyAuth(CredentialLocation.HEADER, "X-Api-Key"),
            api_key=f"not-a-real-key-{uuid.uuid4().hex}",
            actor=owner,
        )
        made_connectors.append(found.id)
        return str(found.id)

    api = step("create API connector with a key", api_connector)
    if api:
        step("change the key", lambda: connectors.set_key(ws, api, uuid.uuid4().hex, actor=owner))
        step(
            "revise the connector",
            lambda: connectors.revise(
                ws, api, document=openapi(("getAnything", "listItems")), actor=owner
            ),
        )
        step("block", lambda: connectors.block(ws, api, ["listItems"], actor=owner))
        step("unblock", lambda: connectors.unblock(ws, api, actor=owner))

    def other_connector(**kind: Any) -> str:
        found = connectors.create(ws, description="", auth=None, api_key=None, actor=owner, **kind)
        made_connectors.append(found.id)
        return str(found.id)

    web = step(
        "create web connector",
        lambda: other_connector(name="t15 web", web_hosts=["example.com"]),
    )
    knowledge = step(
        "create knowledge connector",
        lambda: other_connector(name="t15 handbook", knowledge=True),
    )
    if knowledge:

        def upload() -> None:
            for name, text in (
                ("leave.md", "Staff get 23 days of leave. The codeword is MARMOT-42."),
                ("extra.md", "Visitors park on level 3."),
            ):
                documents.upload(ws, knowledge, name, text.encode(), actor=owner)
            wait(lambda: all(s == "INDEXED" for _, s in documents.list(ws, knowledge)), timeout=600)

        step("upload and index documents", upload)
        step(
            "delete a document",
            lambda: documents.delete(ws, knowledge, "extra.md", actor=owner),
        )
    step("enable the GitHub catalog connector", lambda: catalog.enable(ws, GITHUB.id, actor=owner))

    def spec(tools: list[dict[str, Any]], **changes: Any) -> AgentSpec:
        return AgentSpec.model_validate(
            {
                "name": "role test",
                "instructions": "Use the tool the user asks for, then answer in one sentence.",
                "model": {
                    "provider": "bedrock",
                    "model_id": MODEL,
                    "inference": {"max_tokens": 600},
                },
                "limits": {
                    "max_iterations": 4,
                    "max_tokens_per_run": 30000,
                    "timeout_seconds": 120,
                },
                "tools": tools,
                **changes,
            }
        )

    def new_agent(agent_spec: AgentSpec) -> str:
        found = app.state.agent_repository.create(ws, agent_spec)
        made_agents.append(found.id)
        return str(found.id)

    def publish(agent_id: str, number: int) -> str:
        publishing.create_version(ws, agent_id, expected_revision=1, actor=owner)
        d = publishing.publish(ws, agent_id, number, actor=owner)
        wait(
            lambda: (
                lifecycle.deployment(ws, agent_id, d.id).state
                in (
                    DeploymentState.LIVE,
                    DeploymentState.EVALUATION_FAILED,
                    DeploymentState.BUILD_FAILED,
                )
            )
        )
        wait(lambda: not publishing.report(ws, agent_id, d.id).scoring)
        state = lifecycle.deployment(ws, agent_id, d.id)
        record("role_published", version=number, state=state.state.value, reason=state.reason)
        if state.state is not DeploymentState.LIVE:
            raise RuntimeError(f"not live: {state.state.value}")
        return str(d.id)

    tools: list[dict[str, Any]] = []
    if api:
        tools.append({"connector_id": api, "operations": ["getAnything"]})
    if web:
        tools.append({"connector_id": web, "operations": ["fetch"]})
    if knowledge:
        tools.append({"connector_id": knowledge, "operations": ["Retrieve"]})
    agent = new_agent(spec(tools, memory=True, builtin_tools=["code_interpreter"]))
    publishing.put_cases(
        ws,
        agent,
        [
            EvalCase(
                name="reads a page",
                message="Fetch https://example.com/ and tell me the page's title.",
                contains=["Example Domain"],
                expect="Says that the page's title is Example Domain.",
            )
        ],
        actor=owner,
    )
    first = step("publish with every tool and a test case", lambda: publish(agent, 1))

    async def ask(principal: str, message: str, conversation: str | None = None) -> None:
        prepared = await runs.prepare_invoke(
            ws, principal, agent, None, as_member=False, conversation_id=conversation
        )
        text, error, called = "", None, []
        async for event in runs.stream(prepared, message):
            if isinstance(event, TextDelta):
                text += event.text
            elif isinstance(event, ToolCall):
                called.append(event.name.split("___")[-1])
            elif isinstance(event, RunError):
                error = event.code
        record("role_run", tools=called, error=error, reply=text.strip()[:200])
        if error:
            raise RuntimeError(error)

    member = str(uuid.uuid4())

    def invoke_as_key() -> None:
        asyncio.run(ask("apikey:t15", "Fetch https://example.com/ and give the title."))
        if api:
            asyncio.run(ask("apikey:t15", "Call getAnything once and say what URL it saw."))
        if knowledge:
            asyncio.run(ask("apikey:t15", "Search the documents: how many days of leave?"))
        asyncio.run(ask("apikey:t15", "Use the code interpreter to compute 37 * 91."))

    if first:
        step("invoke as an API key (AWS sign-in)", invoke_as_key)

        def conversation() -> None:
            chat = app.state.conversations.create(ws, member, agent).id
            asyncio.run(ask(member, "I work from the Pune office.", chat))
            asyncio.run(ask(member, "Which office do I work from?", chat))

        step("a conversation with memory", conversation)

        def memory() -> None:
            service = app.state.conversations
            wait(lambda: bool(service.facts(ws, member, agent)), timeout=300)
            facts = service.facts(ws, member, agent)
            record("role_memory", facts=len(facts))
            service.forget(ws, member, agent, facts[0].id)
            service.forget(ws, member, agent)

        step("see and delete memory", memory)

        def forget_member() -> None:
            job, _ = lifecycle.member_cleanup(ws, member)
            publishing.run_job(job, lambda: None)

        step("forget a removed member", forget_member)
        step("report", lambda: publishing.report(ws, agent, first))
        step(
            "drift check",
            lambda: record(
                "role_drift", findings=[f.resource for f in publishing.drift(ws, agent)]
            ),
        )
        publishing.put_cases(ws, agent, [], actor=owner)
        step("publish a second version", lambda: publish(agent, 2))

    async def test_chat() -> None:
        prepared = await runs.prepare_test_chat(ws, owner, agent)
        async for event in runs.stream(prepared, "Say hello."):
            if isinstance(event, RunError):
                raise RuntimeError(event.code)

    step("local test chat (InvokeModel)", lambda: asyncio.run(test_chat()))

    def per_user_agent() -> None:
        github = new_agent(spec([{"catalog": GITHUB.id, "operations": ["getAuthenticatedUser"]}]))
        deployment = publish(github, 1)
        manifest = lifecycle.deployment(ws, github, deployment).manifest
        assert manifest is not None  # noqa: S101 (narrows the type)
        found = admin.client("bedrock-agentcore-control").get_harness(
            harnessId=manifest.harness_id
        )["harness"]
        authorizer = found.get("authorizerConfiguration", {}).get("customJWTAuthorizer", {})
        [claim] = authorizer.get("customClaims", [{}])
        wanted = claim.get("authorizingClaimMatchValue", {}).get("claimMatchValue", {})
        record(
            "role_per_user_harness",
            member_sign_in=manifest.member_sign_in,
            claim=claim.get("inboundTokenClaimName"),
            is_this_workspace=wanted.get("matchValueString") == ws,
            clients=len(authorizer.get("allowedClients", [])),
        )
        record(
            "role_per_user_harness_sigv4",
            answer=refused(
                lambda: (
                    session()
                    .client("bedrock-agentcore")
                    .invoke_harness(
                        harnessArn=manifest.harness_arn,
                        runtimeSessionId=f"t15-{uuid.uuid4().hex}",
                        messages=[{"role": "user", "content": [{"text": "hi"}]}],
                    )
                )
            ),
        )

    step("publish an agent with a per-user connector", per_user_agent)

    def denials() -> None:
        control = session().client("bedrock-agentcore-control")
        data = session().client("bedrock-agentcore")
        iam = session().client("iam")
        harness = f"arn:aws:bedrock-agentcore:us-east-1:{account_id()}:harness/cordin_dev_x"
        trust = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
        record(
            "role_denials",
            update_harness=refused(lambda: control.update_harness(harnessId="x_dev-AbCdE12345")),
            command=refused(
                lambda: data.invoke_agent_runtime_command(
                    agentRuntimeArn=harness,
                    runtimeSessionId="t15-" + "0" * 40,
                    body={"command": "id"},
                )
            ),
            role_without_boundary=refused(
                lambda: iam.create_role(
                    Path="/cordin/dev/agents/",
                    RoleName="cordin-dev-agent-t15-no-boundary",
                    AssumeRolePolicyDocument=json.dumps(trust),
                )
            ),
            role_elsewhere=refused(
                lambda: iam.create_role(
                    RoleName="cordin-t15-elsewhere", AssumeRolePolicyDocument=json.dumps(trust)
                )
            ),
            list_users=refused(lambda: iam.list_users()),
        )

    step("what the role is refused", denials)

    for agent_id in made_agents:
        step(
            "delete an agent",
            lambda a=agent_id: publishing.delete_agent(ws, a, actor=owner, role=Role.OWNER),
        )
    step(
        "clean up after deleted agents",
        lambda: wait(
            lambda: not [j for j in lifecycle.pending_jobs() if j.agent_id in made_agents],
            timeout=600,
        ),
    )
    # Including any whose creation failed part way: its secret goes with it.
    for connector_id in [c.id for c in connectors.connectors(ws)]:
        step("delete a connector", lambda c=connector_id: connectors.delete(ws, c, actor=owner))
    step("disable the catalog connector", lambda: catalog.disable(ws, GITHUB.id, actor=owner))
    app.state.job_runner.stop()
    control = admin.client("bedrock-agentcore-control")
    record(
        "role_left_over",
        harnesses=len(control.list_harnesses().get("harnesses", [])),
        log_groups=len(
            admin.client("logs").describe_log_groups(
                logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/harness_"
            )["logGroups"]
        ),
    )
    print(json.dumps({"done": True}))


def score_only(cfg: Settings, admin: Any) -> None:
    """One agent with one judged case: the scoring path alone, under the role."""
    create_table(create_dynamodb_client(cfg), cfg.dynamodb_table)
    app = create_app(cfg)
    publishing = app.state.publishing
    owner = str(uuid.uuid4())
    ws = app.state.workspaces.create(owner, None, "t15").id
    app.state.job_runner.start()
    spec = AgentSpec.model_validate(
        {
            "name": "score test",
            "instructions": "Answer in one sentence.",
            "model": {"provider": "bedrock", "model_id": MODEL},
        }
    )
    agent = app.state.agent_repository.create(ws, spec)
    case = EvalCase(name="greets", message="Say hello.", expect="Greets the user in one sentence.")
    publishing.put_cases(ws, agent.id, [case], actor=owner)
    try:
        publishing.create_version(ws, agent.id, expected_revision=1, actor=owner)
        d = publishing.publish(ws, agent.id, 1, actor=owner)
        wait(lambda: app.state.lifecycle.evaluation(ws, agent.id, d.id) is not None)
        wait(lambda: not publishing.report(ws, agent.id, d.id).scoring)
        found = publishing.report(ws, agent.id, d.id)
        assert found.evaluation is not None  # noqa: S101 (narrows the type)
        [result] = found.evaluation.cases
        record(
            "role_score",
            state=found.deployment.state.value,
            score=None if result.score is None else result.score.model_dump(),
        )
    finally:
        wait(lambda: app.state.lifecycle.pointer(ws, agent.id).candidate is None)
        publishing.delete_agent(ws, agent.id, actor=owner, role=Role.OWNER)
        wait(lambda: not [j for j in app.state.lifecycle.pending_jobs() if j.agent_id == agent.id])
        app.state.job_runner.stop()
    control = admin.client("bedrock-agentcore-control")
    record(
        "role_left_over",
        harnesses=len(control.list_harnesses().get("harnesses", [])),
    )
    print(json.dumps({"done": True}))


def cmd_run(args: argparse.Namespace) -> None:
    if os.environ.get("AWS_PROFILE") != "cordin-dev":
        sys.exit("run with AWS_PROFILE=cordin-dev; the script switches to the backend role")
    account_id()  # read and cached with the owner's profile, for redacting the results
    admin = boto3.session.Session(profile_name="cordin-dev", region_name=REGION)
    admin.client("sts").get_caller_identity()  # credentials resolved before the switch
    port = free_port()
    local = start(port, in_memory=True)
    try:
        cfg = settings(f"http://127.0.0.1:{port}")
        os.environ["AWS_PROFILE"] = BACKEND_PROFILE
        args.test(cfg, admin)
    finally:
        local.stop()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run, test=run)
    sub.add_parser("score").set_defaults(fn=cmd_run, test=score_only)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
