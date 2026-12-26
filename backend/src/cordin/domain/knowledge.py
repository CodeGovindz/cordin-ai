"""Knowledge connectors (Task 12, ADR-0013): documents an agent can search.

A knowledge connector is a workspace connector backed by its own Amazon Bedrock Managed
Knowledge Base. Its one operation, `Retrieve`, is the gateway's built-in knowledge base
connector with everything fixed except the query text (Task 12 F81, F82). It has one
revision: the settings never change, only the documents, which published versions read as
they are now (a declared mutable dependency, ADR-0005).
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Final

from cordin.domain.connectors import (
    ConnectorValidationError,
    Operation,
    ParsedSchema,
    schema_sha256,
)

KNOWLEDGE_OPERATION: Final = "Retrieve"
CONNECTOR_SOURCE: Final = "bedrock-knowledge-bases"
RESULTS_PER_SEARCH: Final = 5
# One inline upload request must stay under 6,000,000 bytes, and base64 adds a third
# (Task 12 F79).
MAX_DOCUMENT_BYTES: Final = 4 * 1024 * 1024
# Owner's choice (2026-12-25): at $5 per GB-month this is at most $0.10 a month.
MAX_WORKSPACE_BYTES: Final = 20 * 1024 * 1024
MAX_DOCUMENTS: Final = 100  # per knowledge connector

_DOCX: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DOCUMENT_TYPES: Final[dict[str, str]] = {
    ".pdf": "application/pdf",
    ".docx": _DOCX,
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".html": "text/html",
}
# The first bytes a binary format must have; text formats must be UTF-8.
_MAGIC: Final[dict[str, bytes]] = {".pdf": b"%PDF-", ".docx": b"PK\x03\x04"}
DOCUMENT_NAME_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,127}$"
_NAME_RE: Final = re.compile(DOCUMENT_NAME_PATTERN)


@dataclass(frozen=True, slots=True)
class Document:
    """A file uploaded to a knowledge connector, as Cordin records it."""

    name: str
    size: int
    uploaded_by: str
    uploaded_at: datetime


def check_document(name: str, data: bytes) -> str:
    """The MIME type of an upload that may be indexed. It comes from the file name, and
    the content must match it."""
    if not _NAME_RE.fullmatch(name):
        raise ConnectorValidationError(
            "name the file with letters, digits, spaces, '.', '_' or '-' (at most 128)"
        )
    suffix = PurePosixPath(name).suffix.lower()
    mime = DOCUMENT_TYPES.get(suffix)
    if mime is None:
        raise ConnectorValidationError("only " + ", ".join(sorted(DOCUMENT_TYPES)) + " files")
    if not data:
        raise ConnectorValidationError("the file is empty")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ConnectorValidationError("a file can be at most 4 MB")
    magic = _MAGIC.get(suffix)
    if magic is not None:
        if not data.startswith(magic):
            raise ConnectorValidationError(f"the content is not a {suffix} file")
    else:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ConnectorValidationError(f"a {suffix} file must be UTF-8 text") from None
    return mime


def knowledge_definition() -> str:
    """Canonical JSON of what every knowledge target is: what a version pins and the
    drift check compares. The knowledge base is the connector's own."""
    return json.dumps(
        {"operation": KNOWLEDGE_OPERATION, "results": RESULTS_PER_SEARCH},
        sort_keys=True,
        separators=(",", ":"),
    )


def target_configuration(knowledge_base_id: str, description: str) -> dict[str, Any]:
    """The gateway target: `Retrieve` on one knowledge base, the caller choosing only
    the query text."""
    return {
        "connector": {
            "source": {"connectorId": CONNECTOR_SOURCE},
            "configurations": [
                {
                    "name": KNOWLEDGE_OPERATION,
                    "description": description[:500],
                    "parameterValues": _parameter_values(knowledge_base_id),
                    "parameterOverrides": [
                        {
                            "path": "$.retrievalQuery.text",
                            "description": "What to look for in the documents.",
                            "visible": True,
                        }
                    ],
                }
            ],
        }
    }


def _parameter_values(knowledge_base_id: str) -> dict[str, Any]:
    return {
        "knowledgeBaseId": knowledge_base_id,
        "retrievalConfiguration": {
            "managedSearchConfiguration": {"numberOfResults": RESULTS_PER_SEARCH}
        },
    }


def definition_of(mcp: Mapping[str, Any], knowledge_base_id: str) -> str | None:
    """The definition a target's `mcp` configuration has now, or None if it is no longer
    the query-only `Retrieve` on the connector's own knowledge base."""
    connector = mcp.get("connector", {})
    configurations = connector.get("configurations") or []
    if connector.get("source", {}).get("connectorId") != CONNECTOR_SOURCE:
        return None
    if len(configurations) != 1 or configurations[0].get("name") != KNOWLEDGE_OPERATION:
        return None
    found = configurations[0]
    visible = [o.get("path") for o in found.get("parameterOverrides") or [] if o.get("visible")]
    if found.get("parameterValues") != _parameter_values(knowledge_base_id):
        return None
    if visible != ["$.retrievalQuery.text"]:
        return None
    return knowledge_definition()


def parse_knowledge() -> ParsedSchema:
    """The same shape `parse_openapi` returns, so connectors treat all kinds alike."""
    canonical = knowledge_definition()
    return ParsedSchema(
        canonical=canonical,
        sha256=schema_sha256(canonical),
        server_url="",
        operations=(
            # The tool filter shapes the results, so they are not passed on whole.
            Operation(
                KNOWLEDGE_OPERATION, "post", "/", "Search the documents", has_response_schema=True
            ),
        ),
    )
