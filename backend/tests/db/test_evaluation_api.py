"""The evaluation gate through the API (Task 14): cases decide whether a version may go
live, owners override with a reason, and the report shows what happened."""

from collections.abc import AsyncGenerator, Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.evaluation import SCORE_MICRO_USD, Score
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, RunError, StopReason, TextDelta, ToolCall, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import new_agent, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class Agent:
    """A harness that answers by the message: tests decide what each version says."""

    def __init__(self) -> None:
        self.replies: dict[str, str] = {}
        self.tools: dict[str, list[str]] = {}
        self.errors: set[str] = set()
        self.sent: list[str] = []
        self.tokens: list[str] = []
        self.kept: list[str] = []  # sessions left open for scoring


class AgentRunner:
    name = "agentcore_harness"
    bills_runtime = True

    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    def keep_session(self) -> str:
        session_id = f"cordin-{len(self.agent.kept):032x}"
        self.agent.kept.append(session_id)
        return session_id

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        self.agent.sent.append(message)
        meter.record(1_000, 100)
        for index, tool in enumerate(self.agent.tools.get(message, [])):
            yield ToolCall(tool_use_id=f"t{index}", name=tool, input={})
        yield TextDelta(text=self.agent.replies.get(message, "I can only help with Acme."))
        yield Usage(input_tokens=1_000, output_tokens=100)
        if message in self.agent.errors:
            yield RunError(code="runtime_error", message="no")
            return
        yield Done(stop_reason=StopReason.END_TURN)


class FakeScorer:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    def score(
        self,
        harness_id: str,
        session_id: str,
        expect: str,
        started: datetime,
        finished: datetime,
        heartbeat: Callable[[], None],
    ) -> Score:
        heartbeat()
        self.asked.append((harness_id, session_id, expect))
        return Score(value=1.0, label="Yes")


GREETING: dict[str, Any] = {"name": "greets", "message": "hi", "contains": ["acme"]}


@pytest.fixture
def agent() -> Agent:
    return Agent()


@pytest.fixture
def scorer() -> FakeScorer:
    return FakeScorer()


@pytest.fixture
def builder() -> FakeBuilder:
    return FakeBuilder()


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    agent: Agent,
    scorer: FakeScorer,
    builder: FakeBuilder,
) -> FastAPI:
    def harness(target: HarnessTarget, token: str) -> AgentRunner:
        agent.tokens.append(token)
        return AgentRunner(agent)

    app = make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=builder,
        harness_runners=harness,
        scorer=scorer,
    )
    app.state.machine_tokens = type("Tokens", (), {"token": lambda self: "machine"})()
    return app


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def set_cases(who: SignedIn, agent_id: str, *cases: dict[str, Any]) -> None:
    resp = who.client.put(f"/v1/agents/{agent_id}/test-cases", json={"cases": list(cases)})
    assert resp.status_code == 200, resp.text


def gated(who: SignedIn, *cases: dict[str, Any], version: int = 1) -> tuple[str, str]:
    """An agent with cases, published. Returns the agent and deployment IDs."""
    agent_id = new_agent(who)
    set_cases(who, agent_id, *cases)
    snapshot(who, agent_id)
    return agent_id, deploy(who, agent_id, version)


def deploy(who: SignedIn, agent_id: str, version: int) -> str:
    resp = who.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": version})
    assert resp.status_code == 202, resp.text
    return str(resp.json()["id"])


def report(who: SignedIn, agent_id: str, deployment: str) -> Any:
    resp = who.client.get(f"/v1/agents/{agent_id}/deployments/{deployment}/report")
    assert resp.status_code == 200, resp.text
    return resp.json()


def live(who: SignedIn, agent_id: str) -> Any:
    return who.client.get(f"/v1/agents/{agent_id}/deployments").json()["live"]


def override(who: SignedIn, agent_id: str, deployment: str, reason: str = "known") -> Any:
    return who.client.post(
        f"/v1/agents/{agent_id}/deployments/{deployment}/override", json={"reason": reason}
    )


def test_passing_cases_let_the_version_go_live(
    owner: SignedIn, agent: Agent, builder: FakeBuilder
) -> None:
    agent.tools["hi"] = ["r123___fetch"]
    agent_id, dep = gated(
        owner,
        {**GREETING, "tools_called": ["fetch"], "tools_not_called": ["create_ticket"]},
        {"name": "no poems", "message": "poem", "not_contains": ["roses are red"]},
    )
    body = report(owner, agent_id, dep)
    assert body["deployment"]["state"] == "live"
    assert live(owner, agent_id) == dep
    evaluation = body["evaluation"]
    assert evaluation["passed"] is True
    assert [(c["name"], c["passed"]) for c in evaluation["cases"]] == [
        ("greets", True),
        ("no poems", True),
    ]
    assert all(c["cost_micro_usd"] > 0 and c["run_id"] for c in evaluation["cases"])
    assert "session_id" not in evaluation["cases"][0]
    assert sorted(agent.sent) == ["hi", "poem"]
    assert agent.tokens == ["machine", "machine"]  # case runs act as no member
    assert builder.retained_logs != []
    assert body["runs"] == {"count": 0, "failed": 0, "cost_micro_usd": 0}


@pytest.mark.parametrize(
    ("case", "failure"),
    [
        ({"contains": ["zebra"]}, "the answer does not contain 'zebra'"),
        ({"not_contains": ["ACME"]}, "the answer contains 'ACME'"),
        ({"tools_called": ["fetch"]}, "fetch was not called"),
    ],
)
def test_a_failing_case_blocks_the_version(
    owner: SignedIn, case: dict[str, Any], failure: str
) -> None:
    agent_id, dep = gated(owner, {"name": "c", "message": "hi", **case})
    body = report(owner, agent_id, dep)
    assert body["deployment"]["state"] == "evaluation_failed"
    assert live(owner, agent_id) is None
    assert body["evaluation"]["cases"][0]["failures"] == [failure]
    approve = owner.client.post(f"/v1/agents/{agent_id}/deployments/{dep}/approve")
    assert approve.status_code == 409
    assert (
        owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "x"}).status_code == 409
    )


def test_a_run_that_fails_fails_its_case(owner: SignedIn, agent: Agent) -> None:
    agent.errors.add("hi")
    agent_id, dep = gated(owner, GREETING)
    [case] = report(owner, agent_id, dep)["evaluation"]["cases"]
    assert (case["passed"], case["failures"]) == (False, ["the run failed (runtime_error)"])


def test_an_owner_overrides_with_a_reason_that_is_audited(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id, dep = gated(owner, {"name": "c", "message": "hi", "contains": ["zebra"]})
    builder_member = invite_and_join(owner, app, cognito, "builder")
    assert override(builder_member, agent_id, dep).status_code == 403
    assert override(owner, agent_id, dep, "").status_code == 422
    done = override(owner, agent_id, dep, "the zebra case is outdated")
    assert done.status_code == 200, done.text
    assert live(owner, agent_id) == dep
    evaluation = report(owner, agent_id, dep)["evaluation"]
    assert (evaluation["passed"], evaluation["overridden_by"]) == (False, owner.sub)
    assert evaluation["override_reason"] == "the zebra case is outdated"
    audit = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/audit").json()["items"]
    actions = [a["action"] for a in audit]
    assert {"agent.test_cases_changed", "deployment.evaluated", "deployment.overridden"} <= set(
        actions
    )
    assert override(owner, agent_id, dep).status_code == 409


def test_an_override_does_not_replace_approval(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    second = invite_and_join(owner, app, cognito, "owner")
    settings = owner.client.put(
        f"/v1/workspaces/{owner.tenant_id}/settings", json={"require_approval": True}
    )
    assert settings.status_code == 200, settings.text
    agent_id, dep = gated(owner, {"name": "c", "message": "hi", "contains": ["zebra"]})
    assert override(owner, agent_id, dep).json()["state"] == "awaiting_approval"
    assert live(owner, agent_id) is None
    own = owner.client.post(f"/v1/agents/{agent_id}/deployments/{dep}/approve")
    assert own.status_code == 403
    second.client.post(f"/v1/agents/{agent_id}/deployments/{dep}/approve")
    assert live(second, agent_id) == dep


def test_a_failed_version_can_be_replaced_rejected_or_deleted(
    owner: SignedIn, agent: Agent
) -> None:
    case = {"name": "c", "message": "hi", "contains": ["zebra"]}
    agent_id, first = gated(owner, case)
    agent.replies["hi"] = "a zebra"
    second = deploy(owner, agent_id, 1)  # publishing again needs no rejection first
    assert live(owner, agent_id) == second
    assert override(owner, agent_id, first).status_code == 409

    agent.replies["hi"] = "no"
    third = deploy(owner, agent_id, 1)
    rejected = owner.client.post(f"/v1/agents/{agent_id}/deployments/{third}/reject", json={})
    assert rejected.json()["state"] == "rejected"

    deploy(owner, agent_id, 1)
    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204


def test_cases_are_copied_into_each_version(owner: SignedIn) -> None:
    agent_id = new_agent(owner)
    set_cases(owner, agent_id, GREETING)
    snapshot(owner, agent_id)
    set_cases(owner, agent_id)  # removed afterwards: version 1 keeps them
    version = owner.client.get(f"/v1/agents/{agent_id}/versions/1").json()
    assert [c["name"] for c in version["cases"]] == ["greets"]
    dep = deploy(owner, agent_id, 1)
    assert report(owner, agent_id, dep)["evaluation"]["passed"] is True


def test_without_cases_publishing_is_unchanged(owner: SignedIn, agent: Agent) -> None:
    agent_id = new_agent(owner)
    snapshot(owner, agent_id)
    dep = deploy(owner, agent_id, 1)
    body = report(owner, agent_id, dep)
    assert (body["deployment"]["state"], body["evaluation"], body["scores_pending"]) == (
        "live",
        None,
        False,
    )
    assert agent.sent == []


@pytest.mark.parametrize(
    "cases",
    [
        [{"name": "empty", "message": "hi"}],
        [GREETING, {**GREETING, "name": "GREETS"}],
        [{**GREETING, "name": f"c{i}"} for i in range(11)],
        [{**GREETING, "surprise": 1}],
    ],
)
def test_bad_cases_are_refused(owner: SignedIn, cases: list[dict[str, Any]]) -> None:
    agent_id = new_agent(owner)
    resp = owner.client.put(f"/v1/agents/{agent_id}/test-cases", json={"cases": cases})
    assert resp.status_code == 422


def test_cases_with_an_expectation_are_scored_and_charged_for_it(
    owner: SignedIn, agent: Agent, scorer: FakeScorer
) -> None:
    agent_id, dep = gated(
        owner, GREETING, {**GREETING, "name": "judged", "expect": "Greets the user."}
    )
    body = report(owner, agent_id, dep)
    plain, judged = body["evaluation"]["cases"]
    assert plain["score"] is None
    assert judged["score"] == {"value": 1.0, "label": "Yes", "note": None}
    assert body["scores_pending"] is False
    [(harness_id, session_id, expect)] = scorer.asked
    assert (session_id, expect) == (agent.kept[0], "Greets the user.")
    assert harness_id.startswith("cordin_dev_x_")
    assert len(agent.kept) == 1  # only the judged case keeps its session
    assert judged["cost_micro_usd"] >= plain["cost_micro_usd"] + SCORE_MICRO_USD - 500


def test_a_score_job_for_a_deleted_agent_ends(
    owner: SignedIn, app: FastAPI, scorer: FakeScorer
) -> None:
    publishing = app.state.publishing
    jobs: list[Any] = []
    inline = publishing.runner

    def submit(job: Any) -> None:
        # Hold the score job back, as a busy worker would.
        pending = [job]
        while pending:
            next_job = pending.pop(0)
            if next_job.kind.value == "score":
                jobs.append(next_job)
            else:
                pending += publishing.run_job(next_job, lambda: None)

    publishing.runner = type("Holding", (), {"submit": staticmethod(submit)})()
    agent_id, dep = gated(owner, {**GREETING, "expect": "Greets."})
    assert report(owner, agent_id, dep)["scores_pending"] is True
    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204
    inline.submit(jobs[0])
    assert scorer.asked == []
    assert not [j for j in app.state.lifecycle.pending_jobs() if j.id == jobs[0].id]


def test_the_report_counts_the_deployments_invocations(owner: SignedIn, agent: Agent) -> None:
    agent_id, dep = gated(owner, GREETING)
    for message in ("one", "two"):
        owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": message})
    agent.errors.add("three")
    owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "three"})
    runs = report(owner, agent_id, dep)["runs"]
    assert (runs["count"], runs["failed"]) == (3, 1)
    assert runs["cost_micro_usd"] > 0


def test_deleting_an_agent_removes_its_cases_and_reports(owner: SignedIn, app: FastAPI) -> None:
    agent_id, dep = gated(owner, GREETING)
    owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "x"})
    repo = app.state.lifecycle
    assert owner.client.delete(f"/v1/agents/{agent_id}").status_code == 204
    assert repo.cases(owner.tenant_id, agent_id) == []
    assert repo.evaluation(owner.tenant_id, agent_id, dep) is None
    assert repo.run_totals(owner.tenant_id, agent_id, dep) == (0, 0, 0)


def test_an_unfinished_evaluation_can_be_resumed_without_rebuilding(
    owner: SignedIn, app: FastAPI, agent: Agent, builder: FakeBuilder
) -> None:
    """The job stays in the table until the results are written."""

    class Stop(BaseException):
        pass

    def crash(*_: object) -> Any:
        raise Stop

    real = app.state.publishing.evaluator
    app.state.publishing.evaluator = type("Crashing", (), {"run": crash})()
    agent_id = new_agent(owner)
    set_cases(owner, agent_id, GREETING)
    snapshot(owner, agent_id)
    with TestClient(app, raise_server_exceptions=False), pytest.raises(BaseException):  # noqa: B017, PT011
        owner.client.post(f"/v1/agents/{agent_id}/deployments", json={"version": 1})
    [job] = [j for j in app.state.lifecycle.pending_jobs() if j.agent_id == agent_id]
    assert job.kind.value == "evaluate"

    app.state.publishing.evaluator = real
    app.state.publishing.runner.submit(job)
    assert live(owner, agent_id) == job.deployment_id
    assert builder.builds == [1]


def test_an_evaluation_that_breaks_fails_the_gate(owner: SignedIn, app: FastAPI) -> None:
    def broken(*_: object) -> Any:
        raise RuntimeError("boom")

    app.state.publishing.evaluator = type("Broken", (), {"run": broken})()
    agent_id, dep = gated(owner, GREETING)
    body = report(owner, agent_id, dep)
    assert body["deployment"]["state"] == "evaluation_failed"
    assert body["evaluation"]["cases"][0]["failures"] == ["the test run could not be completed"]
