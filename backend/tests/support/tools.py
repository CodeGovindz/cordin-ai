"""Connector test helpers: OpenAPI documents, a resolver without DNS and a fake tool
backend (the AWS side of connectors)."""

from collections.abc import Iterable, Sequence
from typing import Any

from cordin.domain.catalog import CatalogConnector
from cordin.domain.compiler import UserGateway
from cordin.domain.connectors import Connector, ConnectorRevision
from cordin.integrations.agentcore_knowledge import KnowledgeError
from cordin.integrations.agentcore_tools import Credential, ToolBackendError

PUBLIC_IP = "93.184.215.14"
TOOLS_GATEWAY_ARN = (
    "arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/cordin-dev-tools-abcdefghij"
)


def public_resolver(host: str) -> Iterable[str]:
    return [PUBLIC_IP]


def openapi_doc(
    operations: Sequence[str] = ("getAnything",),
    *,
    server: str = "https://api.example.com/v1",
    title: str = "Example",
) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for i, op in enumerate(operations):
        paths[f"/op{i}"] = {
            "get": {
                "operationId": op,
                "summary": f"Run {op}",
                "responses": {"200": {"description": "ok"}},
            }
        }
    return {
        "openapi": "3.0.3",
        "info": {"title": title, "version": "1"},
        "servers": [{"url": server}],
        "paths": paths,
    }


def connector_payload(
    operations: Sequence[str] = ("getAnything",), *, name: str = "Example", key: bool = True
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name, "openapi": openapi_doc(operations)}
    if key:
        body["auth"] = {"location": "header", "parameter_name": "X-API-Key"}
        body["api_key"] = "sk-test-not-a-real-key-12345"
    return body


USER_GATEWAY = UserGateway(
    gateway_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:gateway/cordin-dev-user-tools-abcdefghij",
    exchange_provider_arn="arn:aws:bedrock-agentcore:us-east-1:000000000000:token-vault/default/"
    "oauth2credentialprovider/cordin-dev-exchange",
    exchange_secret_arn="arn:aws:secretsmanager:us-east-1:000000000000:secret:"
    "cordin/dev/cognito/exchange-AbCdEf",
)
PORTAL_URL = (
    "https://cordin-dev-user-tools.consent-portal.bedrock-agentcore.us-east-1.amazonaws.com"
)


class FakeUserTools:
    """The per-user gateway in memory. `connectors` are the ones with an OAuth app."""

    def __init__(self, connectors: Sequence[str] = ("github",)) -> None:
        self.connectors = set(connectors)
        self.targets: dict[str, str] = {}  # target name -> ID
        self.fail_with: str | None = None

    @property
    def gateway(self) -> UserGateway:
        return USER_GATEWAY

    @property
    def portal_url(self) -> str:
        return PORTAL_URL

    def available(self, connector: CatalogConnector) -> bool:
        return connector.id in self.connectors

    def ensure_target(self, connector: CatalogConnector) -> str:
        if self.fail_with is not None:
            message, self.fail_with = self.fail_with, None
            raise ToolBackendError(message)
        return self.targets.setdefault(connector.target_name, f"U{len(self.targets):09d}")


class FakeKnowledge:
    """Knowledge bases' documents in memory. `fail_with` makes the next upload fail."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, tuple[bytes, str]]] = {}  # by knowledge base
        self.fail_with: str | None = None

    def ingest(self, kb_id: str, source_id: str, name: str, data: bytes, mime: str) -> None:
        if self.fail_with is not None:
            message, self.fail_with = self.fail_with, None
            raise KnowledgeError(message)
        self.documents.setdefault(kb_id, {})[name] = (data, mime)

    def statuses(self, kb_id: str, source_id: str) -> dict[str, str]:
        return dict.fromkeys(self.documents.get(kb_id, {}), "INDEXED")

    def delete_document(self, kb_id: str, source_id: str, name: str) -> None:
        self.documents.get(kb_id, {}).pop(name, None)


class FakeTools:
    """Targets and credentials in memory. `fail_with` makes the next target fail."""

    def __init__(self) -> None:
        self.targets: dict[str, dict[str, Any]] = {}  # by target name
        self.keys: dict[tuple[str, str], str] = {}
        self.fail_with: str | None = None
        self.deleted_targets: list[str] = []
        self.blocks: dict[str, str] = {}  # kill-switch policy name -> statement
        self.web_available = True  # the fetch function is configured (Task 11b)
        self.knowledge_available = True  # the knowledge role is configured (Task 12)
        self.knowledge = FakeKnowledge()
        self.knowledge_bases: dict[str, str] = {}  # connector ID -> knowledge base ID
        self._ids = 0

    def create_knowledge_base(self, tenant_id: str, connector_id: str) -> tuple[str, str]:
        if self.fail_with is not None:
            message, self.fail_with = self.fail_with, None
            raise KnowledgeError(message)
        kb_id = self.knowledge_bases.setdefault(connector_id, f"KB{len(self.knowledge_bases):08d}")
        return kb_id, "DS00000001"

    def delete_knowledge_base(self, connector_id: str) -> None:
        kb_id = self.knowledge_bases.pop(connector_id, None)
        self.knowledge.documents.pop(str(kb_id), None)

    def put_credential(self, tenant_id: str, connector_id: str, api_key: str) -> Credential:
        self.keys[(tenant_id, connector_id)] = api_key
        name = f"cordin-dev-{connector_id.replace('_', '-')}"
        return Credential(
            provider_arn="arn:aws:acps:us-east-1:000000000000:token-vault/default/"
            f"apikeycredentialprovider/{name}",
            secret_arn="arn:aws:secretsmanager:us-east-1:000000000000:secret:"
            f"cordin/dev/connectors/{tenant_id}/{connector_id}-AbCdEf",
        )

    def delete_credential(self, tenant_id: str, connector_id: str) -> None:
        self.keys.pop((tenant_id, connector_id), None)

    def create_target(
        self,
        connector: Connector,
        revision: ConnectorRevision,
        schema: str,
        credential: Credential | None,
    ) -> str:
        if self.fail_with is not None:
            message, self.fail_with = self.fail_with, None
            raise ToolBackendError(message)
        if connector.auth is not None and credential is None:
            raise ToolBackendError("the connector has no stored API key")
        found = self.targets.get(revision.target_name)
        if found is not None:
            return str(found["targetId"])
        self._ids += 1
        target_id = f"T{self._ids:09d}"
        self.targets[revision.target_name] = {
            "targetId": target_id,
            "schema": schema,
            "credential": credential,
        }
        return target_id

    def delete_target(self, target_name: str) -> None:
        if self.blocks and any(target_name in s for s in self.blocks.values()):
            raise AssertionError("a block still names this target's tools")
        if self.targets.pop(target_name, None) is not None:
            self.deleted_targets.append(target_name)

    @property
    def gateway_arn(self) -> str:
        return TOOLS_GATEWAY_ARN

    def put_block(self, name: str, statement: str, description: str) -> None:
        if self.fail_with is not None:
            message, self.fail_with = self.fail_with, None
            raise ToolBackendError(message)
        self.blocks[name] = statement

    def remove_block(self, name: str) -> None:
        self.blocks.pop(name, None)
