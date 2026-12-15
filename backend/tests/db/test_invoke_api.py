"""Invoking published agents, with a session or an API key (Task 7b)."""

from collections.abc import Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.domain.models import ModelRef
from cordin.runners.local_strands import LocalStrandsRunner
from tests.conftest import make_auth_app
from tests.db.test_publishing_api import new_agent, publish, snapshot
from tests.db.test_test_chat_api import parse_sse
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import spec_payload
from tests.support.auth import FakeClock, FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo
from tests.support.scripted_model import ScriptedModel, Turn

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class Models:
    """A fresh scripted model per run; remembers each so tests can read the prompt."""

    def __init__(self) -> None:
        self.made: list[ScriptedModel] = []

    def __call__(self, _: ModelRef) -> ScriptedModel:
        model = ScriptedModel([Turn(chunks=["Hi", "!"], input_tokens=1_000, output_tokens=100)])
        self.made.append(model)
        return model

    @property
    def last_prompt(self) -> str | None:
        prompt: str | None = self.made[-1].calls[0]["system_prompt"]
        return prompt


@pytest.fixture
def models() -> Models:
    return Models()


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    clock: FakeClock,
    models: Models,
) -> FastAPI:
    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        runner=LocalStrandsRunner(models),
        clock=clock,
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


@pytest.fixture
def bare(app: FastAPI) -> Iterator[TestClient]:
    """A client with no session cookie, as a program using an API key would be."""
    with TestClient(app) as client:
        yield client


def published_agent(owner: SignedIn, instructions: str = "Version one.") -> str:
    agent_id = new_agent(owner, instructions=instructions)
    snapshot(owner, agent_id)
    publish(owner, agent_id, 1)
    return agent_id


def create_key(
    owner: SignedIn, *agent_ids: str, workspace: str | None = None, **extra: Any
) -> dict[str, Any]:
    resp = owner.client.post(
        f"/v1/workspaces/{workspace or owner.tenant_id}/api-keys",
        json={"name": "CI bot", "agent_ids": list(agent_ids), **extra},
    )
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def invoke(client: TestClient, agent_id: str, key: str | None = None, **headers: str) -> Any:
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    return client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"}, headers=headers)


# ----------------------------------------------------------------- with a session


def test_any_member_invokes_the_live_version(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, models: Models
) -> None:
    agent_id = published_agent(owner, "Version one.")
    owner.client.put(
        f"/v1/agents/{agent_id}",
        json=spec_payload(instructions="Unpublished draft."),
        headers={"If-Match": '"1"'},
    )
    viewer = invite_and_join(owner, app, cognito, "viewer")

    resp = invoke(viewer.client, agent_id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["text"], body["status"], body["version"]) == ("Hi!", "succeeded", 1)
    assert (body["cost_micro_usd"], body["usage_estimated"]) == (605, False)
    assert models.last_prompt == "Version one."  # not the draft
    run = owner.client.get(f"/v1/runs/{body['run_id']}").json()
    assert (run["kind"], run["started_by"], run["deployment_id"]) == (
        "invoke",
        viewer.sub,
        body["deployment_id"],
    )
    usage = viewer.client.get(f"/v1/workspaces/{owner.tenant_id}/usage").json()
    assert usage["you"]["spent_micro_usd"] == 605


def test_rollback_changes_what_invoke_runs(owner: SignedIn, models: Models) -> None:
    agent_id = new_agent(owner, instructions="One.")
    snapshot(owner, agent_id)
    owner.client.put(
        f"/v1/agents/{agent_id}",
        json=spec_payload(instructions="Two."),
        headers={"If-Match": '"1"'},
    )
    snapshot(owner, agent_id, revision=2)
    publish(owner, agent_id, 1)
    publish(owner, agent_id, 2)

    invoke(owner.client, agent_id)
    assert models.last_prompt == "Two."
    owner.client.post(f"/v1/agents/{agent_id}/rollback")
    assert invoke(owner.client, agent_id).json()["version"] == 1
    assert models.last_prompt == "One."


def test_unpublished_and_unknown_agents(owner: SignedIn) -> None:
    draft = new_agent(owner)

    not_published = invoke(owner.client, draft)
    unknown = invoke(owner.client, f"agt_{'0' * 32}")

    assert (not_published.status_code, not_published.json()["error"]["code"]) == (
        409,
        "agent_not_published",
    )
    assert unknown.status_code == 404


def test_invoke_streams_events_when_asked(owner: SignedIn) -> None:
    agent_id = published_agent(owner)

    resp = invoke(owner.client, agent_id, Accept="text/event-stream")

    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    assert events[0]["type"] == "run_started"
    assert events[0]["version"] == 1
    assert events[-1]["type"] == "done"


# ----------------------------------------------------------------- with an API key


def test_api_key_invokes_listed_agents_only(
    owner: SignedIn, bare: TestClient, models: Models
) -> None:
    allowed, other = published_agent(owner), published_agent(owner)
    created = create_key(owner, allowed)
    key = created["key"]
    assert key.startswith(f"{created['id']}.")

    ok = invoke(bare, allowed, key)
    assert ok.status_code == 200, ok.text
    assert invoke(bare, other, key).status_code == 404

    run = owner.client.get(f"/v1/runs/{ok.json()['run_id']}").json()
    assert run["started_by"] == f"apikey:{created['id']}"
    # The key has its own meter: the owner's personal usage is untouched.
    usage = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/usage").json()
    assert (usage["workspace"]["spent_micro_usd"], usage["you"]["spent_micro_usd"]) == (605, 0)


def test_key_is_shown_once_and_never_stored_in_clear(owner: SignedIn) -> None:
    agent_id = published_agent(owner)
    created = create_key(owner, agent_id)

    listed = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/api-keys")
    audit = owner.client.get(f"/v1/workspaces/{owner.tenant_id}/audit").text

    secret = created["key"].split(".", 1)[1]
    assert secret not in listed.text
    assert secret not in audit
    assert listed.json()["items"][0]["status"] == "active"
    assert "key" not in listed.json()["items"][0]


@pytest.mark.parametrize(
    "mangle",
    [
        lambda k: k[:-1] + ("A" if k[-1] != "A" else "B"),  # wrong secret
        lambda k: "ck_0000000000000000." + k.split(".", 1)[1],  # unknown key ID
        lambda k: k.split(".", 1)[0],  # no secret
        lambda k: "not-a-key",
    ],
    ids=["wrong-secret", "unknown-id", "no-secret", "garbage"],
)
def test_bad_keys_are_refused_alike(owner: SignedIn, bare: TestClient, mangle: Any) -> None:
    agent_id = published_agent(owner)
    key = create_key(owner, agent_id)["key"]

    resp = invoke(bare, agent_id, mangle(key))

    assert resp.status_code == 401
    assert resp.json()["error"] == {
        "code": "invalid_api_key",
        "message": "The API key is not valid.",
        "request_id": resp.json()["error"]["request_id"],
        "details": [],
    }


def test_revoked_and_expired_keys_stop_working(
    owner: SignedIn, bare: TestClient, clock: FakeClock, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id = published_agent(owner)
    revoked = create_key(owner, agent_id)
    short = create_key(owner, agent_id, expires_in_days=1)

    assert (
        owner.client.delete(
            f"/v1/workspaces/{owner.tenant_id}/api-keys/{revoked['id']}"
        ).status_code
        == 204
    )
    assert invoke(bare, agent_id, revoked["key"]).status_code == 401
    assert invoke(bare, agent_id, short["key"]).status_code == 200

    clock.advance(timedelta(days=1, seconds=1))
    assert invoke(bare, agent_id, short["key"]).status_code == 401
    # A day later the owner's browser session has expired too: sign in again.
    again = sign_in(app, cognito, sub=owner.sub).client
    statuses = {
        k["id"]: k["status"]
        for k in again.get(f"/v1/workspaces/{owner.tenant_id}/api-keys").json()["items"]
    }
    assert statuses == {revoked["id"]: "revoked", short["id"]: "expired"}
    actions = [
        e["action"] for e in again.get(f"/v1/workspaces/{owner.tenant_id}/audit").json()["items"]
    ]
    assert actions[:3] == ["apikey.revoked", "apikey.created", "apikey.created"]


def test_key_and_cookie_together_are_refused(owner: SignedIn) -> None:
    agent_id = published_agent(owner)
    key = create_key(owner, agent_id)["key"]

    resp = invoke(owner.client, agent_id, key)

    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "ambiguous_credentials")


def test_key_outlives_its_creator_leaving(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito, bare: TestClient
) -> None:
    second = invite_and_join(owner, app, cognito, "owner")
    agent_id = published_agent(second)  # in the shared workspace (X-Workspace-Id)
    key = create_key(second, agent_id, workspace=owner.tenant_id)["key"]

    left = second.client.delete(f"/v1/workspaces/{owner.tenant_id}/members/{second.sub}")

    assert left.status_code == 204
    assert invoke(bare, agent_id, key).status_code == 200


def test_only_owners_manage_keys_and_agents_must_exist(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    agent_id = published_agent(owner)
    builder = invite_and_join(owner, app, cognito, "builder")
    url = f"/v1/workspaces/{owner.tenant_id}/api-keys"

    assert builder.client.post(url, json={"name": "x", "agent_ids": [agent_id]}).status_code == 403
    assert builder.client.get(url).status_code == 403
    unknown = owner.client.post(url, json={"name": "x", "agent_ids": [f"agt_{'0' * 32}"]})
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (400, "unknown_agent")
    for body in (
        {"name": "x", "agent_ids": []},
        {"name": "x", "agent_ids": [agent_id, agent_id]},
        {"name": "x", "agent_ids": [agent_id], "expires_in_days": 366},
        {"name": "x", "agent_ids": ["nope"]},
    ):
        assert owner.client.post(url, json=body).status_code == 422, body
