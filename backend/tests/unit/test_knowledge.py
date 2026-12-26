"""Knowledge connectors on the AWS side (Task 12): the knowledge base and its source, the
gateway target, drift, and errors without identifiers."""

from typing import Any

import pytest
from botocore.exceptions import ClientError

from cordin.core.http_guard import MAX_UPLOAD_BYTES
from cordin.domain.connectors import schema_sha256
from cordin.domain.knowledge import (
    MAX_DOCUMENT_BYTES,
    definition_of,
    knowledge_definition,
    parse_knowledge,
    target_configuration,
)
from cordin.integrations.agentcore_knowledge import AgentCoreKnowledge, KnowledgeError

ROLE = "arn:aws:iam::000000000000:role/cordin-dev-knowledge"
CONNECTOR = "con_" + "ab" * 12


def error(code: str, message: str = "arn:aws:bedrock:us-east-1:000000000000:x") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "op")


class FakeAgent:
    """The `bedrock-agent` client: everything is ready on the second read."""

    def __init__(self) -> None:
        self.kbs: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: ClientError | None = None

    def _call(self, name: str, kw: dict[str, Any]) -> None:
        self.calls.append((name, kw))
        if self.fail is not None:
            raise self.fail

    def list_knowledge_bases(self, **_: Any) -> dict[str, Any]:
        return {"knowledgeBaseSummaries": list(self.kbs.values())}

    def create_knowledge_base(self, **kw: Any) -> dict[str, Any]:
        self._call("create_knowledge_base", kw)
        kb_id = f"KB{len(self.kbs):08d}"
        self.kbs[kb_id] = {"knowledgeBaseId": kb_id, "name": kw["name"], "status": "CREATING"}
        return {"knowledgeBase": self.kbs[kb_id]}

    def get_knowledge_base(self, knowledgeBaseId: str) -> dict[str, Any]:  # noqa: N803
        found = dict(self.kbs[knowledgeBaseId])
        self.kbs[knowledgeBaseId]["status"] = "ACTIVE"
        return {"knowledgeBase": found}

    def list_data_sources(self, knowledgeBaseId: str) -> dict[str, Any]:  # noqa: N803
        return {"dataSourceSummaries": self.sources.get(knowledgeBaseId, [])}

    def create_data_source(self, **kw: Any) -> dict[str, Any]:
        self._call("create_data_source", kw)
        source = {"dataSourceId": "DS00000001", "name": kw["name"], "status": "AVAILABLE"}
        self.sources.setdefault(kw["knowledgeBaseId"], []).append(source)
        return {"dataSource": source}

    def get_data_source(self, knowledgeBaseId: str, dataSourceId: str) -> dict[str, Any]:  # noqa: N803
        return {"dataSource": self.sources[knowledgeBaseId][0]}

    def delete_knowledge_base(self, knowledgeBaseId: str) -> None:  # noqa: N803
        self._call("delete_knowledge_base", {"knowledgeBaseId": knowledgeBaseId})
        del self.kbs[knowledgeBaseId]

    def ingest_knowledge_base_documents(self, **kw: Any) -> None:
        self._call("ingest", kw)

    def named(self, op: str) -> list[dict[str, Any]]:
        return [kw for name, kw in self.calls if name == op]


def knowledge(agent: FakeAgent) -> AgentCoreKnowledge:
    return AgentCoreKnowledge(agent=agent, role_arn=ROLE, stage="dev", sleep=lambda _: None)


def test_each_connector_gets_one_tagged_knowledge_base_with_a_custom_source() -> None:
    agent = FakeAgent()

    first = knowledge(agent).ensure("ws-1", CONNECTOR)
    again = knowledge(agent).ensure("ws-1", CONNECTOR)  # repeated after a crash

    assert first == again == ("KB00000000", "DS00000001")
    [kb] = agent.named("create_knowledge_base")
    assert kb["name"] == "cordin-dev-con-" + "ab" * 12
    assert kb["roleArn"] == ROLE
    assert kb["tags"]["cordin:knowledge"] == "dev"  # the gateway role may search only these
    [source] = agent.named("create_data_source")
    config = source["dataSourceConfiguration"]["managedKnowledgeBaseConnectorConfiguration"]
    assert config["connectorParameters"]["type"] == "CUSTOM"
    assert source["dataDeletionPolicy"] == "DELETE"


def test_delete_asks_once_and_a_missing_knowledge_base_is_fine() -> None:
    agent = FakeAgent()
    knowledge(agent).ensure("ws-1", CONNECTOR)

    knowledge(agent).delete(CONNECTOR)
    knowledge(agent).delete(CONNECTOR)

    assert len(agent.named("delete_knowledge_base")) == 1


def test_aws_errors_carry_no_identifiers() -> None:
    agent = FakeAgent()
    agent.fail = error("AccessDeniedException")

    with pytest.raises(KnowledgeError) as raised:
        knowledge(agent).ingest("KB00000000", "DS00000001", "a.txt", b"x", "text/plain")

    assert "000000000000" not in str(raised.value)
    assert "arn:" not in str(raised.value)
    assert "AccessDeniedException" in str(raised.value)


def test_the_target_searches_one_knowledge_base_with_only_the_query_open() -> None:
    mcp = target_configuration("KB00000000", "Search the handbook")

    [configuration] = mcp["connector"]["configurations"]
    assert configuration["name"] == "Retrieve"
    assert configuration["parameterValues"]["knowledgeBaseId"] == "KB00000000"
    assert [o["path"] for o in configuration["parameterOverrides"]] == ["$.retrievalQuery.text"]
    found = definition_of(mcp, "KB00000000")
    assert found == knowledge_definition()
    assert schema_sha256(found) == parse_knowledge().sha256


@pytest.mark.parametrize("change", ["other_kb", "more_results", "open_filter", "other_tool"])
def test_a_changed_target_is_drift(change: str) -> None:
    mcp = target_configuration("KB00000000", "d")
    [configuration] = mcp["connector"]["configurations"]
    if change == "other_kb":
        configuration["parameterValues"]["knowledgeBaseId"] = "KB99999999"
    elif change == "more_results":
        configuration["parameterValues"]["retrievalConfiguration"] = {}
    elif change == "open_filter":
        configuration["parameterOverrides"].append({"path": "$.userContext", "visible": True})
    else:
        configuration["name"] = "AgenticRetrieveStream"

    assert definition_of(mcp, "KB00000000") is None


def test_the_upload_limit_matches_the_document_limit() -> None:
    assert MAX_UPLOAD_BYTES == MAX_DOCUMENT_BYTES
