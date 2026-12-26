"""Each knowledge connector's Managed Knowledge Base and its documents (Task 12, ADR-0013).

- One knowledge base per connector, named from the connector ID, so a call repeated after
  a crash finds what the first one created. Workspaces never share an index.
- One custom data source in it. Documents are sent inline; nothing goes to S3.
- Deleting is not waited for: it takes about 4 minutes, and AWS finishes it alone
  (Task 12 F86).

Knowledge base IDs stay inside Cordin: no API response or tool result carries one.
"""

import logging
import time
from collections.abc import Callable, Iterator
from typing import Any, Final

from botocore.exceptions import ClientError

logger = logging.getLogger("cordin.integrations.agentcore_knowledge")

SCOPE_TAG: Final = "cordin:knowledge"  # the gateway role may search only tagged ones
_SOURCE_NAME: Final = "uploads"
_NOT_FOUND: Final = "ResourceNotFoundException"


class KnowledgeError(Exception):
    """AWS refused or failed a knowledge base change. The message has no identifiers."""


class AgentCoreKnowledge:
    def __init__(
        self,
        *,
        agent: Any,  # the `bedrock-agent` client
        role_arn: str,
        stage: str,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        poll_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._agent = agent
        self._role = role_arn
        self._stage = stage
        self._sleep = sleep
        self._monotonic = monotonic
        self._poll_seconds = poll_seconds
        self._timeout = timeout_seconds

    def name(self, connector_id: str) -> str:
        return f"cordin-{self._stage}-{connector_id.replace('_', '-')}"

    def _pages(self, call: Callable[..., Any], key: str, **kw: Any) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = call(**kw, **({"nextToken": token} if token else {}))
            yield from page.get(key, [])
            token = page.get("nextToken")
            if not token:
                return

    def _wait(self, read: Callable[[], str], busy: str, what: str) -> str:
        deadline = self._monotonic() + self._timeout
        while (status := read()) == busy:
            if self._monotonic() > deadline:
                raise KnowledgeError(f"timed out creating the {what}")
            self._sleep(self._poll_seconds)
        return status

    # ------------------------------------------------------------------ the knowledge base

    def find(self, connector_id: str) -> str | None:
        name = self.name(connector_id)
        for kb in self._pages(self._agent.list_knowledge_bases, "knowledgeBaseSummaries"):
            if kb["name"] == name:
                return str(kb["knowledgeBaseId"])
        return None

    def ensure(self, tenant_id: str, connector_id: str) -> tuple[str, str]:
        """(knowledge base ID, data source ID), creating what is missing."""
        try:
            kb_id = self.find(connector_id) or self._create(tenant_id, connector_id)
            status = self._wait(
                lambda: str(
                    self._agent.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]["status"]
                ),
                "CREATING",
                "knowledge base",
            )
            if status != "ACTIVE":
                raise KnowledgeError(f"the knowledge base is {status}")
            return kb_id, self._ensure_source(kb_id)
        except ClientError as exc:
            raise self._failed("create the knowledge base", exc) from None

    def _create(self, tenant_id: str, connector_id: str) -> str:
        made = self._agent.create_knowledge_base(
            name=self.name(connector_id),
            roleArn=self._role,
            knowledgeBaseConfiguration={
                "type": "MANAGED",
                "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"},
            },
            tags={
                "project": "cordin-ai",
                "stage": self._stage,
                SCOPE_TAG: self._stage,
                "workspace": tenant_id,
                "connector": connector_id,
            },
        )
        return str(made["knowledgeBase"]["knowledgeBaseId"])

    def _ensure_source(self, kb_id: str) -> str:
        found = next(
            (
                str(s["dataSourceId"])
                for s in self._pages(
                    self._agent.list_data_sources, "dataSourceSummaries", knowledgeBaseId=kb_id
                )
                if s["name"] == _SOURCE_NAME
            ),
            None,
        )
        source_id = found or str(
            self._agent.create_data_source(
                knowledgeBaseId=kb_id,
                name=_SOURCE_NAME,
                dataDeletionPolicy="DELETE",
                dataSourceConfiguration={
                    "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
                    "managedKnowledgeBaseConnectorConfiguration": {
                        "connectorParameters": {
                            "type": "CUSTOM",
                            "version": "1",
                            "aclEnabled": False,
                        },
                        # Text only: image extraction was not tested.
                        "mediaExtractionConfiguration": {
                            "imageExtractionConfiguration": {"imageExtractionStatus": "DISABLED"}
                        },
                    },
                },
            )["dataSource"]["dataSourceId"]
        )
        status = self._wait(
            lambda: str(
                self._agent.get_data_source(knowledgeBaseId=kb_id, dataSourceId=source_id)[
                    "dataSource"
                ]["status"]
            ),
            "CREATING",
            "data source",
        )
        if status != "AVAILABLE":
            raise KnowledgeError(f"the data source is {status}")
        return source_id

    def delete(self, connector_id: str) -> None:
        """Ask AWS to delete the connector's knowledge base, with its documents."""
        try:
            kb_id = self.find(connector_id)
            if kb_id is None:
                return
            self._agent.delete_knowledge_base(knowledgeBaseId=kb_id)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in (_NOT_FOUND, "ConflictException"):  # gone, or already going
                raise self._failed("delete the knowledge base", exc) from None

    # ------------------------------------------------------------------ documents

    def ingest(self, kb_id: str, source_id: str, name: str, data: bytes, mime: str) -> None:
        """Send a document, replacing one of the same name. Indexing goes on after this."""
        try:
            self._agent.ingest_knowledge_base_documents(
                knowledgeBaseId=kb_id,
                dataSourceId=source_id,
                documents=[
                    {
                        "content": {
                            "dataSourceType": "CUSTOM",
                            "custom": {
                                "customDocumentIdentifier": {"id": name},
                                "sourceType": "IN_LINE",
                                "inlineContent": {
                                    "type": "BYTE",
                                    "byteContent": {"data": data, "mimeType": mime},
                                },
                            },
                        }
                    }
                ],
            )
        except ClientError as exc:
            raise self._failed("upload the document", exc) from None

    def statuses(self, kb_id: str, source_id: str) -> dict[str, str]:
        """Indexing status by document name, e.g. `INDEXED` or `FAILED`."""
        try:
            return {
                str(d["identifier"]["custom"]["id"]): str(d["status"])
                for d in self._pages(
                    self._agent.list_knowledge_base_documents,
                    "documentDetails",
                    knowledgeBaseId=kb_id,
                    dataSourceId=source_id,
                )
            }
        except ClientError as exc:
            raise self._failed("list the documents", exc) from None

    def delete_document(self, kb_id: str, source_id: str, name: str) -> None:
        try:
            self._agent.delete_knowledge_base_documents(
                knowledgeBaseId=kb_id,
                dataSourceId=source_id,
                documentIdentifiers=[{"dataSourceType": "CUSTOM", "custom": {"id": name}}],
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != _NOT_FOUND:
                raise self._failed("delete the document", exc) from None

    def _failed(self, what: str, exc: ClientError) -> KnowledgeError:
        """AWS's messages name the account and resources: log the code, say what failed."""
        code = str(exc.response.get("Error", {}).get("Code", "unknown"))
        logger.warning("knowledge base call failed", extra={"what": what, "error": code})
        return KnowledgeError(f"AWS could not {what} ({code}).")
