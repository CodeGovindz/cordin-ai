"""Documents of knowledge connectors (Task 12, ADR-0013).

An upload is recorded first, within the workspace's storage cap, then sent to the
connector's knowledge base; if AWS refuses it, the record is put back as it was. Deleting
removes the document from AWS first, so a record never disappears while its text is still
searchable.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from typing import Protocol

from cordin.core.errors import AppError, NotFoundError, ServiceBusyError
from cordin.domain.connectors import Connector, ConnectorKind, ConnectorValidationError
from cordin.domain.knowledge import Document, check_document
from cordin.integrations.agentcore_knowledge import KnowledgeError
from cordin.repositories.connectors import ConnectorRepository
from cordin.repositories.documents import DocumentRepository

logger = logging.getLogger("cordin.services.documents")


class DocumentsUnavailableError(ServiceBusyError):
    code = "knowledge_unavailable"

    def __init__(self) -> None:
        super().__init__("Knowledge connectors need the knowledge role (cordin-<stage>-tools).")


class InvalidDocumentError(AppError):
    code = "invalid_document"


class NotKnowledgeError(AppError):
    code = "not_a_knowledge_connector"

    def __init__(self) -> None:
        super().__init__("Only knowledge connectors hold documents.")


class DocumentNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Document not found.")


class KnowledgeFailedError(AppError):
    status_code = HTTPStatus.BAD_GATEWAY
    code = "knowledge_failed"


class Knowledge(Protocol):
    def ingest(self, kb_id: str, source_id: str, name: str, data: bytes, mime: str) -> None: ...

    def statuses(self, kb_id: str, source_id: str) -> dict[str, str]: ...

    def delete_document(self, kb_id: str, source_id: str, name: str) -> None: ...


class DocumentService:
    def __init__(
        self,
        connectors: ConnectorRepository,
        documents: DocumentRepository,
        knowledge: Knowledge | None,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._connectors = connectors
        self._documents = documents
        self._knowledge = knowledge
        self._clock = clock

    def _ready(self, tenant_id: str, connector_id: str) -> tuple[Knowledge, str, str]:
        """(backend, knowledge base ID, data source ID) of a usable knowledge connector."""
        connector = self._connectors.get(tenant_id, connector_id)  # 404 first
        if connector.kind is not ConnectorKind.KNOWLEDGE:
            raise NotKnowledgeError()
        if self._knowledge is None:
            raise DocumentsUnavailableError()
        return (self._knowledge, *_ids(connector))

    def list(self, tenant_id: str, connector_id: str) -> list[tuple[Document, str]]:
        """Each document with its indexing status in AWS."""
        knowledge, kb_id, source_id = self._ready(tenant_id, connector_id)
        documents = self._documents.list(tenant_id, connector_id)
        if not documents:
            return []
        try:
            statuses = knowledge.statuses(kb_id, source_id)
        except KnowledgeError as exc:
            raise KnowledgeFailedError(str(exc)) from None
        return [(d, statuses.get(d.name, "NOT_FOUND")) for d in documents]

    def stored_bytes(self, tenant_id: str) -> int:
        return self._documents.stored_bytes(tenant_id)

    def upload(
        self, tenant_id: str, connector_id: str, name: str, data: bytes, *, actor: str
    ) -> Document:
        knowledge, kb_id, source_id = self._ready(tenant_id, connector_id)
        try:
            mime = check_document(name, data)
        except ConnectorValidationError as exc:
            raise InvalidDocumentError(str(exc)) from None
        previous = self._documents.get(tenant_id, connector_id, name)
        document = Document(name=name, size=len(data), uploaded_by=actor, uploaded_at=self._clock())
        self._documents.put(tenant_id, connector_id, document, previous, actor=actor)
        try:
            knowledge.ingest(kb_id, source_id, name, data, mime)
        except KnowledgeError as exc:
            if previous is None:
                self._documents.remove(tenant_id, connector_id, document, actor=actor)
            else:  # AWS still holds the earlier content
                self._documents.put(tenant_id, connector_id, previous, document, actor=actor)
            raise KnowledgeFailedError(str(exc)) from None
        return document

    def delete(self, tenant_id: str, connector_id: str, name: str, *, actor: str) -> None:
        knowledge, kb_id, source_id = self._ready(tenant_id, connector_id)
        document = self._documents.get(tenant_id, connector_id, name)
        if document is None:
            raise DocumentNotFoundError()
        try:
            knowledge.delete_document(kb_id, source_id, name)
        except KnowledgeError as exc:
            raise KnowledgeFailedError(str(exc)) from None
        self._documents.remove(tenant_id, connector_id, document, actor=actor)


def _ids(connector: Connector) -> tuple[str, str]:
    if connector.deleting or connector.knowledge_base_id is None or not connector.data_source_id:
        raise InvalidDocumentError("this knowledge connector is not ready for documents")
    return connector.knowledge_base_id, connector.data_source_id
