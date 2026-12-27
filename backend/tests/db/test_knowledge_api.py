"""Knowledge connectors through the API (Task 12): creating one, uploading and deleting
documents, the storage limits, roles, deletion and the charge per search."""

from collections.abc import AsyncGenerator, Sequence
from typing import TYPE_CHECKING, Any

import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from cordin.core.config import Settings
from cordin.domain.agents import AgentSpec
from cordin.domain.conversations import Exchange
from cordin.domain.knowledge import MAX_DOCUMENT_BYTES
from cordin.repositories import documents as documents_repository
from cordin.runners.base import RunnerEvent, UsageMeter
from cordin.runners.events import Done, StopReason, ToolCall, Usage
from cordin.runners.harness import HarnessTarget
from tests.conftest import make_auth_app
from tests.db.test_publish_worker import FakeBuilder
from tests.db.test_publishing_api import publish, snapshot
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import make_spec
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import LocalDynamo
from tests.support.tools import FakeTools

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


class SearchingRunner:
    """A harness run that calls the tools it is told to."""

    name = "agentcore_harness"
    bills_runtime = True

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    async def run(
        self,
        spec: AgentSpec,
        message: str,
        meter: UsageMeter,
        history: Sequence[Exchange] = (),
    ) -> AsyncGenerator[RunnerEvent, None]:
        for i, name in enumerate(self._calls):
            yield ToolCall(tool_use_id=f"t{i}", name=name, input={})
        meter.record(1_000, 100)
        yield Usage(input_tokens=1_000, output_tokens=100)
        yield Done(stop_reason=StopReason.END_TURN)


@pytest.fixture
def tools() -> FakeTools:
    return FakeTools()


@pytest.fixture
def calls() -> list[str]:
    return []


@pytest.fixture
def app(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    tools: FakeTools,
    calls: list[str],
) -> FastAPI:
    def runner(target: HarnessTarget, token: str) -> SearchingRunner:
        return SearchingRunner(calls)

    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        builder=FakeBuilder(),
        harness_runners=runner,
        tools=tools,
    )


@pytest.fixture
def owner(app: FastAPI, cognito: FakeCognito) -> SignedIn:
    return sign_in(app, cognito)


def base(owner: SignedIn) -> str:
    return f"/v1/workspaces/{owner.tenant_id}/connectors"


def create(owner: SignedIn, name: str = "Handbook") -> str:
    resp = owner.client.post(base(owner), json={"name": name, "knowledge": True})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def upload(client: SignedIn, url: str, name: str, data: bytes) -> Any:
    return client.client.put(f"{url}/documents/{name}", content=data)


def test_an_owner_creates_a_knowledge_connector_with_one_search_operation(
    owner: SignedIn, tools: FakeTools
) -> None:
    connector_id = create(owner)

    body = owner.client.get(f"{base(owner)}/{connector_id}").json()

    assert body["kind"] == "knowledge"
    [revision] = body["revisions"]
    assert revision["status"] == "ready"
    assert [o["operation_id"] for o in revision["operations"]] == ["Retrieve"]
    assert revision["warnings"] == []
    assert connector_id in tools.knowledge_bases
    # The knowledge base's ID stays inside Cordin.
    assert tools.knowledge_bases[connector_id] not in str(body)


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"web_hosts": ["example.com"]}, "invalid_connector"),
        (
            {"auth": {"location": "header", "parameter_name": "k"}, "api_key": "x"},
            "invalid_connector",
        ),
    ],
)
def test_a_knowledge_connector_takes_nothing_else(
    owner: SignedIn, tools: FakeTools, extra: dict[str, Any], code: str
) -> None:
    resp = owner.client.post(base(owner), json={"name": "n", "knowledge": True, **extra})

    assert (resp.status_code, resp.json()["error"]["code"]) == (400, code)
    assert tools.knowledge_bases == {}


def test_without_the_knowledge_role_nothing_is_recorded(owner: SignedIn, tools: FakeTools) -> None:
    tools.knowledge_available = False

    resp = owner.client.post(base(owner), json={"name": "n", "knowledge": True})

    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "knowledge_unavailable")
    assert owner.client.get(base(owner)).json()["items"] == []


def test_upload_replace_list_and_delete(owner: SignedIn, tools: FakeTools) -> None:
    connector_id = create(owner)
    url = f"{base(owner)}/{connector_id}"

    first = upload(owner, url, "leave.md", b"# Leave\n20 days")
    upload(owner, url, "leave.md", b"# Leave\n25 days a year")
    listed = owner.client.get(f"{url}/documents").json()

    assert first.status_code == 200, first.text
    assert first.json()["status"] == "STARTING"
    [document] = listed["documents"]
    assert (document["name"], document["status"]) == ("leave.md", "INDEXED")
    assert document["size"] == listed["workspace_bytes"] == len(b"# Leave\n25 days a year")
    [stored] = tools.knowledge.documents.values()
    assert stored["leave.md"] == (b"# Leave\n25 days a year", "text/markdown")

    assert owner.client.delete(f"{url}/documents/leave.md").status_code == 204
    after = owner.client.get(f"{url}/documents").json()
    assert (after["documents"], after["workspace_bytes"]) == ([], 0)
    assert owner.client.delete(f"{url}/documents/leave.md").status_code == 404


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("run.exe", b"MZ"),
        ("notes.pdf", b"not a pdf"),
        ("notes.docx", b"not a zip"),
        ("notes.txt", b"\xff\xfe\x00"),
        ("empty.txt", b""),
    ],
)
def test_files_that_cannot_be_indexed_are_refused(
    owner: SignedIn, tools: FakeTools, name: str, data: bytes
) -> None:
    url = f"{base(owner)}/{create(owner)}"

    resp = upload(owner, url, name, data)

    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "invalid_document")
    assert tools.knowledge.documents == {}


def test_a_large_file_is_accepted_up_to_four_megabytes(owner: SignedIn) -> None:
    url = f"{base(owner)}/{create(owner)}"

    fits = upload(owner, url, "big.txt", b"a" * MAX_DOCUMENT_BYTES)
    over = upload(owner, url, "bigger.txt", b"a" * (MAX_DOCUMENT_BYTES + 1))

    assert fits.status_code == 200, fits.text
    assert over.status_code == 413
    # Only the upload route takes a large body.
    other = owner.client.post(base(owner), content=b"a" * 300_000)
    assert other.status_code == 413


def test_the_workspace_storage_cap_holds_across_connectors(
    owner: SignedIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents_repository, "MAX_WORKSPACE_BYTES", 10)
    one = f"{base(owner)}/{create(owner, 'one')}"
    two = f"{base(owner)}/{create(owner, 'two')}"
    assert upload(owner, one, "a.txt", b"123456").status_code == 200

    refused = upload(owner, two, "b.txt", b"12345")
    smaller = upload(owner, one, "a.txt", b"1234")  # replacing frees room

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "storage_limit_reached")
    assert smaller.status_code == 200
    assert upload(owner, two, "b.txt", b"12345").status_code == 200
    assert owner.client.get(f"{two}/documents").json()["workspace_bytes"] == 9


def test_the_document_count_limit_holds(owner: SignedIn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_repository, "MAX_DOCUMENTS", 2)
    url = f"{base(owner)}/{create(owner)}"
    for name in ("a.txt", "b.txt"):
        assert upload(owner, url, name, b"x").status_code == 200

    refused = upload(owner, url, "c.txt", b"x")
    replaced = upload(owner, url, "a.txt", b"xy")

    assert refused.json()["error"]["code"] == "storage_limit_reached"
    assert replaced.status_code == 200


def test_a_refused_upload_leaves_the_record_as_it_was(owner: SignedIn, tools: FakeTools) -> None:
    url = f"{base(owner)}/{create(owner)}"
    upload(owner, url, "a.txt", b"first")

    tools.knowledge.fail_with = "AWS could not upload the document (ThrottlingException)."
    replaced = upload(owner, url, "a.txt", b"second, longer")
    tools.knowledge.fail_with = "AWS could not upload the document (ThrottlingException)."
    new = upload(owner, url, "b.txt", b"other")

    assert (replaced.status_code, new.status_code) == (502, 502)
    listed = owner.client.get(f"{url}/documents").json()
    assert [(d["name"], d["size"]) for d in listed["documents"]] == [("a.txt", 5)]
    assert listed["workspace_bytes"] == 5


def test_builders_upload_but_only_owners_create_and_viewers_only_read(
    owner: SignedIn, app: FastAPI, cognito: FakeCognito
) -> None:
    url = f"{base(owner)}/{create(owner)}"
    builder = invite_and_join(owner, app, cognito, "builder")
    viewer = invite_and_join(owner, app, cognito, "viewer")

    assert (
        builder.client.post(base(owner), json={"name": "n", "knowledge": True}).status_code == 403
    )
    assert upload(builder, url, "a.txt", b"x").status_code == 200
    assert upload(viewer, url, "b.txt", b"x").status_code == 403
    assert viewer.client.delete(f"{url}/documents/a.txt").status_code == 403
    assert builder.client.delete(f"{url}/documents/a.txt").status_code == 204


def test_only_knowledge_connectors_hold_documents(owner: SignedIn) -> None:
    web = owner.client.post(base(owner), json={"name": "w", "web_hosts": ["example.com"]}).json()

    resp = upload(owner, f"{base(owner)}/{web['id']}", "a.txt", b"x")

    assert resp.json()["error"]["code"] == "not_a_knowledge_connector"


def test_it_has_no_schema_to_revise(owner: SignedIn) -> None:
    url = f"{base(owner)}/{create(owner)}"

    resp = owner.client.post(f"{url}/revisions", json={"web_hosts": ["example.com"]})

    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "invalid_connector")


def test_deleting_the_connector_frees_its_storage(owner: SignedIn, tools: FakeTools) -> None:
    connector_id = create(owner)
    keep = f"{base(owner)}/{create(owner, 'keep')}"
    upload(owner, f"{base(owner)}/{connector_id}", "a.txt", b"12345")
    upload(owner, keep, "b.txt", b"12")

    assert owner.client.delete(f"{base(owner)}/{connector_id}").status_code == 204

    assert connector_id not in tools.knowledge_bases
    assert owner.client.get(f"{keep}/documents").json()["workspace_bytes"] == 2


def test_each_search_is_charged_and_reserved(owner: SignedIn, calls: list[str]) -> None:
    connector_id = create(owner)
    target = owner.client.get(f"{base(owner)}/{connector_id}").json()["revisions"][0]["target_name"]
    spec = make_spec().model_dump(mode="json")
    spec["tools"] = [{"connector_id": connector_id, "operations": ["Retrieve"]}]

    agent_id = owner.client.post("/v1/agents", json=spec).json()["id"]
    version = snapshot(owner, agent_id)
    publish(owner, agent_id, 1)

    plain = owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"}).json()
    calls.extend([f"{target}___Retrieve", f"{target}___Retrieve", "other___Retrieve"])
    searched = owner.client.post(f"/v1/agents/{agent_id}/invoke", json={"message": "hi"}).json()

    assert version["tools"][0]["knowledge"] is True
    assert searched["cost_micro_usd"] == plain["cost_micro_usd"] + 2 * 1_000
