"""Connectors: create, revise, change the key, delete, and pin to versions (Task 10).

Each step that changes AWS comes after the database records it, so an interrupted
request leaves something visible that the next request finishes or removes:

- a revision whose target was never confirmed stays `creating` (or `failed`); revisions
  older than the current one that no retained deployment uses are pruned, together with
  their targets (found by name), after every revision that becomes ready;
- a deletion marks the connector `deleting` first; repeating DELETE finishes it.

Retention (ADR-0005): a revision's target is deleted when no deployment that is live,
previous or a candidate uses it, and the versions that pinned it become `archived`.
A connector that such a deployment uses cannot be deleted.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Protocol

from cordin.core.errors import AppError, ConflictError, ServiceBusyError
from cordin.domain.agents import ToolRef
from cordin.domain.compiler import block_policy_name, block_policy_statement
from cordin.domain.connectors import (
    ApiKeyAuth,
    Connector,
    ConnectorKind,
    ConnectorRevision,
    ConnectorValidationError,
    ParsedSchema,
    Pin,
    Resolver,
    RevisionStatus,
    check_server_url,
    new_connector_id,
    new_target_name,
    parse_openapi,
    tool_action,
)
from cordin.domain.knowledge import parse_knowledge
from cordin.domain.lifecycle import PinnedTool
from cordin.domain.web import parse_web
from cordin.integrations.agentcore_knowledge import KnowledgeError
from cordin.integrations.agentcore_tools import Credential, ToolBackendError
from cordin.repositories.connectors import ConnectorNotFoundError, ConnectorRepository
from cordin.repositories.documents import DocumentRepository
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.services.documents import Knowledge

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

logger = logging.getLogger("cordin.services.connectors")


class ConnectorsUnavailableError(ServiceBusyError):
    code = "connectors_unavailable"

    def __init__(self) -> None:
        super().__init__("Connectors need the AgentCore publish target and tool gateway.")


class WebConnectorsUnavailableError(ServiceBusyError):
    code = "web_connectors_unavailable"

    def __init__(self) -> None:
        super().__init__("Web connectors need the fetch function (cordin-<stage>-web-fetch).")


class KnowledgeUnavailableError(ServiceBusyError):
    code = "knowledge_unavailable"

    def __init__(self) -> None:
        super().__init__("Knowledge connectors need the knowledge role (cordin-<stage>-tools).")


class InvalidConnectorError(AppError):
    code = "invalid_connector"


class InvalidToolsError(AppError):
    """A spec's tools name a connector or operation the workspace does not have."""

    status_code = HTTPStatus.UNPROCESSABLE_ENTITY
    code = "invalid_tools"


class ConnectorBuildError(AppError):
    status_code = HTTPStatus.BAD_GATEWAY
    code = "connector_build_failed"


class ConnectorInUseError(ConflictError):
    code = "connector_in_use"

    def __init__(self, agent_ids: Sequence[str]) -> None:
        super().__init__(
            "Agents with a live, previous or candidate deployment use this connector: "
            + ", ".join(sorted(agent_ids))
        )


class ConnectorDeletingError(ConflictError):
    def __init__(self) -> None:
        super().__init__("This connector is being deleted. Repeat DELETE to finish.")


class ToolBackend(Protocol):
    @property
    def web_available(self) -> bool: ...

    @property
    def knowledge_available(self) -> bool: ...

    @property
    def knowledge(self) -> Knowledge | None:
        """Documents of knowledge connectors, if configured."""
        ...

    def create_knowledge_base(self, tenant_id: str, connector_id: str) -> tuple[str, str]:
        """(knowledge base ID, data source ID)."""
        ...

    def delete_knowledge_base(self, connector_id: str) -> None: ...

    def put_credential(self, tenant_id: str, connector_id: str, api_key: str) -> Credential: ...

    def delete_credential(self, tenant_id: str, connector_id: str) -> None: ...

    def create_target(
        self,
        connector: Connector,
        revision: ConnectorRevision,
        schema: str,
        credential: Credential | None,
    ) -> str: ...

    def delete_target(self, target_name: str) -> None: ...

    @property
    def gateway_arn(self) -> str: ...

    def put_block(self, name: str, statement: str, description: str) -> None: ...

    def remove_block(self, name: str) -> None: ...


class ConnectorService:
    def __init__(
        self,
        repo: ConnectorRepository,
        lifecycle: LifecycleRepository,
        backend: ToolBackend | None,
        *,
        clock: Callable[[], datetime],
        documents: DocumentRepository,
        resolve: Resolver | None = None,
    ) -> None:
        self._repo = repo
        self._lifecycle = lifecycle
        self._backend = backend
        self._clock = clock
        self._documents = documents
        self._resolve = resolve

    @property
    def available(self) -> bool:
        return self._backend is not None

    def _need_backend(self) -> ToolBackend:
        if self._backend is None:
            raise ConnectorsUnavailableError()
        return self._backend

    def _parse(
        self, document: Mapping[str, Any] | None, web_hosts: Sequence[str] | None
    ) -> ParsedSchema:
        """An OpenAPI document or a web connector's hosts: exactly one."""
        if (document is None) == (web_hosts is None):
            raise InvalidConnectorError("send either openapi or web_hosts")
        try:
            if web_hosts is not None:
                return parse_web(web_hosts)
            assert document is not None  # noqa: S101 (checked above; for the type checker)
            if self._resolve is None:
                return parse_openapi(dict(document))
            return parse_openapi(dict(document), self._resolve)
        except ConnectorValidationError as exc:
            raise InvalidConnectorError(str(exc)) from None

    def check_addresses(self, tenant_id: str, pinned: Sequence[PinnedTool]) -> None:
        """Resolve again the server of each pinned API connector: a name can start
        pointing somewhere private after it was checked."""
        for tool in pinned:
            if tool.gateway != "tools" or tool.knowledge:
                continue
            revision = self._repo.revision(tenant_id, tool.connector_id, tool.revision)
            if revision.web_hosts or not revision.server_url:
                continue  # the web fetch function checks every address it reads
            try:
                if self._resolve is None:
                    check_server_url(revision.server_url)
                else:
                    check_server_url(revision.server_url, self._resolve)
            except ConnectorValidationError as exc:
                raise InvalidConnectorError(str(exc)) from None

    # ------------------------------------------------------------------ reads

    def get(self, tenant_id: str, connector_id: str) -> Connector:
        return self._repo.get(tenant_id, connector_id)

    def connectors(self, tenant_id: str) -> list[Connector]:
        return self._repo.list(tenant_id)

    def revisions(self, tenant_id: str, connector_id: str) -> list[ConnectorRevision]:
        self._repo.get(tenant_id, connector_id)
        return self._repo.revisions(tenant_id, connector_id)

    # ------------------------------------------------------------------ changes

    def create(
        self,
        tenant_id: str,
        *,
        name: str,
        description: str,
        document: Mapping[str, Any] | None = None,
        web_hosts: Sequence[str] | None = None,
        knowledge: bool = False,
        auth: ApiKeyAuth | None,
        api_key: str | None,
        actor: str,
    ) -> Connector:
        backend = self._need_backend()
        if (auth is None) != (api_key is None):
            raise InvalidConnectorError("send both auth and api_key, or neither")
        if (web_hosts is not None or knowledge) and auth is not None:
            raise InvalidConnectorError("only an openapi connector takes an API key")
        if knowledge:
            if document is not None or web_hosts is not None:
                raise InvalidConnectorError("send one of openapi, web_hosts or knowledge")
            if not backend.knowledge_available:
                raise KnowledgeUnavailableError()  # before anything is recorded
            parsed = parse_knowledge()
        else:
            parsed = self._parse(document, web_hosts)
        if parsed.web_hosts and not backend.web_available:
            raise WebConnectorsUnavailableError()  # before anything is recorded
        now = self._clock()
        connector = Connector(
            id=new_connector_id(),
            tenant_id=tenant_id,
            name=name,
            description=description,
            auth=auth,
            current_revision=0,
            created_by=actor,
            created_at=now,
            updated_at=now,
            kind=(
                ConnectorKind.KNOWLEDGE
                if knowledge
                else ConnectorKind.WEB
                if parsed.web_hosts
                else ConnectorKind.OPENAPI
            ),
        )
        revision = self._new_revision(connector, 1, parsed, actor, now)
        self._repo.create(connector, revision, parsed.canonical, actor=actor)
        credential: Credential | None = None
        if api_key is not None:
            credential = self._store_key(backend, connector, api_key)
            self._repo.set_credential(
                tenant_id,
                connector.id,
                credential.provider_arn,
                credential.secret_arn,
                actor=actor,
                rotated=False,
            )
        if knowledge:
            self._create_knowledge_base(backend, connector, revision)
        self._build(backend, connector, revision, parsed.canonical, credential)
        return self._repo.get(tenant_id, connector.id)

    def _create_knowledge_base(
        self, backend: ToolBackend, connector: Connector, revision: ConnectorRevision
    ) -> None:
        try:
            ids = backend.create_knowledge_base(connector.tenant_id, connector.id)
        except KnowledgeError as exc:
            self._repo.revision_failed(connector.tenant_id, connector.id, revision.number)
            raise ConnectorBuildError(str(exc)) from None
        self._repo.set_knowledge(connector.tenant_id, connector.id, *ids)

    def revise(
        self,
        tenant_id: str,
        connector_id: str,
        document: Mapping[str, Any] | None = None,
        *,
        web_hosts: Sequence[str] | None = None,
        actor: str,
    ) -> Connector:
        """A new schema, or a web connector's new hosts, is a new revision and a new
        target; published versions keep the revision they pinned (ADR-0005)."""
        backend = self._need_backend()
        connector = self._active(tenant_id, connector_id)
        if connector.kind is ConnectorKind.KNOWLEDGE:
            raise InvalidConnectorError("upload documents; this connector has no schema")
        if (web_hosts is not None) != (connector.kind is ConnectorKind.WEB):
            wanted = "web_hosts" if connector.kind is ConnectorKind.WEB else "openapi"
            raise InvalidConnectorError(f"revise this connector with {wanted}")
        parsed = self._parse(document, web_hosts)
        if parsed.web_hosts and not backend.web_available:
            raise WebConnectorsUnavailableError()
        latest = max((r.number for r in self._repo.revisions(tenant_id, connector_id)), default=0)
        revision = self._new_revision(connector, latest + 1, parsed, actor, self._clock())
        self._repo.add_revision(connector, revision, parsed.canonical, actor=actor)
        self._build(backend, connector, revision, parsed.canonical, self._credential(connector))
        if connector.blocked:  # the new revision's operations are blocked too
            self._write_block(backend, connector, self._repo.revisions(tenant_id, connector_id))
        self.prune(tenant_id, connector_id)
        return self._repo.get(tenant_id, connector_id)

    def set_key(self, tenant_id: str, connector_id: str, api_key: str, *, actor: str) -> Connector:
        """Every revision reads the key through the same credential provider, so a new
        key reaches all of them at once. Audited, not versioned (ADR-0004a)."""
        backend = self._need_backend()
        connector = self._active(tenant_id, connector_id)
        if connector.auth is None:
            raise InvalidConnectorError("this connector does not use an API key")
        credential = self._store_key(backend, connector, api_key)
        self._repo.set_credential(
            tenant_id,
            connector_id,
            credential.provider_arn,
            credential.secret_arn,
            actor=actor,
            rotated=True,
        )
        return self._repo.get(tenant_id, connector_id)

    def delete(self, tenant_id: str, connector_id: str, *, actor: str) -> None:
        backend = self._need_backend()
        connector = self._repo.get(tenant_id, connector_id)
        pins = self._repo.pins(tenant_id, connector_id)
        in_use = self._in_use(tenant_id, pins)
        if in_use:
            raise ConnectorInUseError(sorted({p.agent_id for p in in_use}))
        self._repo.mark_deleting(connector, actor=actor)
        for pin in pins:
            self._lifecycle.archive_version(tenant_id, pin.agent_id, pin.version)
        revisions = self._repo.revisions(tenant_id, connector_id)
        backend.remove_block(block_policy_name(connector_id))  # before its targets go
        for revision in revisions:
            backend.delete_target(revision.target_name)
        if connector.auth is not None:
            backend.delete_credential(tenant_id, connector_id)
        if connector.kind is ConnectorKind.KNOWLEDGE:
            try:
                backend.delete_knowledge_base(connector_id)
            except KnowledgeError as exc:
                raise ConnectorBuildError(f"{exc} Repeat DELETE to finish.") from None
            for document in self._documents.list(tenant_id, connector_id):
                self._documents.remove(tenant_id, connector_id, document, actor=actor)
        for pin in pins:
            self._repo.delete_pin(tenant_id, connector_id, pin.agent_id, pin.version)
        for revision in revisions:
            self._repo.delete_revision(tenant_id, connector_id, revision.number)
        self._repo.remove(self._repo.get(tenant_id, connector_id))

    def prune(self, tenant_id: str, connector_id: str) -> None:
        """Delete revisions older than the current one that no retained deployment uses,
        with their targets; archive the versions that pinned them."""
        backend = self._need_backend()
        connector = self._repo.get(tenant_id, connector_id)
        pins = self._repo.pins(tenant_id, connector_id)
        used = {p.revision for p in self._in_use(tenant_id, pins)}
        revisions = self._repo.revisions(tenant_id, connector_id)
        doomed = [
            r for r in revisions if r.number < connector.current_revision and r.number not in used
        ]
        if doomed and connector.blocked:
            # The block must stop naming tools before their targets are deleted.
            kept = [r for r in revisions if r not in doomed]
            self._write_block(backend, connector, kept)
        for revision in doomed:
            stale = [p for p in pins if p.revision == revision.number]
            for pin in stale:
                self._lifecycle.archive_version(tenant_id, pin.agent_id, pin.version)
            backend.delete_target(revision.target_name)
            for pin in stale:
                self._repo.delete_pin(tenant_id, connector_id, pin.agent_id, pin.version)
            self._repo.delete_revision(tenant_id, connector_id, revision.number)
            logger.info(
                "pruned connector revision",
                extra={"connector_id": connector_id, "revision": revision.number},
            )

    # ------------------------------------------------------------------ kill switch

    def block(
        self,
        tenant_id: str,
        connector_id: str,
        operations: Sequence[str] | None,
        *,
        actor: str,
    ) -> Connector:
        """Stop the given operations (all, if None) for every agent version at once,
        until `unblock`. A Cedar `forbid` on the tool gateway; about 10 s to apply."""
        backend = self._need_backend()
        connector = self._active(tenant_id, connector_id)
        revisions = self._repo.revisions(tenant_id, connector_id)
        known = {o.operation_id for r in revisions for o in r.operations}
        chosen = sorted(set(operations or ()))
        if operations is not None:
            if not chosen:
                raise InvalidConnectorError("name at least one operation, or block them all")
            missing = [op for op in chosen if op not in known]
            if missing:
                raise InvalidConnectorError("the connector has no operation " + ", ".join(missing))
        updated = replace(
            connector, blocked_all=operations is None, blocked_operations=tuple(chosen)
        )
        self._write_block(backend, updated, revisions)
        self._repo.set_blocked(
            tenant_id,
            connector_id,
            blocked_all=updated.blocked_all,
            operations=chosen,
            actor=actor,
        )
        return self._repo.get(tenant_id, connector_id)

    def unblock(self, tenant_id: str, connector_id: str, *, actor: str) -> Connector:
        backend = self._need_backend()
        connector = self._active(tenant_id, connector_id)
        if not connector.blocked:
            return connector
        try:
            backend.remove_block(block_policy_name(connector_id))
        except ToolBackendError as exc:
            raise ConnectorBuildError(str(exc)) from None
        self._repo.set_blocked(
            tenant_id, connector_id, blocked_all=False, operations=[], actor=actor
        )
        return self._repo.get(tenant_id, connector_id)

    @staticmethod
    def _write_block(
        backend: ToolBackend, connector: Connector, revisions: Sequence[ConnectorRevision]
    ) -> None:
        """The kill-switch policy for the connector's ready revisions. Only ready ones:
        the actions of a revision without a target do not exist in Cedar."""
        name = block_policy_name(connector.id)
        actions = [
            tool_action(r.target_name, o.operation_id)
            for r in revisions
            if r.status is RevisionStatus.READY
            for o in r.operations
            if connector.blocks(o.operation_id)
        ]
        try:
            if not actions:
                backend.remove_block(name)
                return
            backend.put_block(
                name,
                block_policy_statement(gateway_arn=backend.gateway_arn, actions=actions),
                f"Kill switch for Cordin connector {connector.id}",
            )
        except ToolBackendError as exc:
            raise ConnectorBuildError(f"The gateway refused the block: {exc}") from None

    # ------------------------------------------------------------------ pinning

    def pin(self, tenant_id: str, refs: Sequence[ToolRef]) -> list[PinnedTool]:
        """The current revision of each referenced connector, if it offers every listed
        operation. Used when a draft is saved (to report mistakes early) and when a
        version is created (to pin)."""
        if not any(r.connector_id is not None for r in refs):
            return []
        self._need_backend()
        pinned: list[PinnedTool] = []
        for i, ref in enumerate(refs):
            if ref.connector_id is None:
                continue  # a catalog connector (services/catalog.py)
            where = f"tools[{i}]"
            try:
                connector = self._repo.get(tenant_id, ref.connector_id)
            except ConnectorNotFoundError:
                raise InvalidToolsError(f"{where}: no such connector in this workspace.") from None
            if connector.deleting:
                raise InvalidToolsError(f"{where}: the connector is being deleted.")
            if connector.current_revision == 0:
                raise InvalidToolsError(f"{where}: the connector has no ready revision.")
            revision = self._repo.revision(tenant_id, ref.connector_id, connector.current_revision)
            missing = [op for op in ref.operations if revision.operation(op) is None]
            if missing:
                raise InvalidToolsError(
                    f"{where}: the connector has no operation " + ", ".join(missing)
                )
            if revision.target_id is None:  # ready revisions always have one
                raise InvalidToolsError(f"{where}: the connector has no ready revision.")
            pinned.append(
                PinnedTool(
                    connector_id=ref.connector_id,
                    revision=revision.number,
                    target_name=revision.target_name,
                    target_id=revision.target_id,
                    schema_sha256=revision.schema_sha256,
                    operations=sorted(ref.operations),
                    knowledge=connector.kind is ConnectorKind.KNOWLEDGE,
                )
            )
        return pinned

    def pin_items(
        self, tenant_id: str, agent_id: str, pinned: Sequence[PinnedTool]
    ) -> "Callable[[int], list[TransactWriteItemTypeDef]]":
        mine = [p for p in pinned if p.gateway == "tools"]
        return lambda version: self._repo.pin_items(tenant_id, agent_id, version, mine)

    # ------------------------------------------------------------------ helpers

    def _active(self, tenant_id: str, connector_id: str) -> Connector:
        connector = self._repo.get(tenant_id, connector_id)
        if connector.deleting:
            raise ConnectorDeletingError()
        return connector

    @staticmethod
    def _credential(connector: Connector) -> Credential | None:
        if connector.credential_provider_arn is None or connector.secret_arn is None:
            return None
        return Credential(
            provider_arn=connector.credential_provider_arn, secret_arn=connector.secret_arn
        )

    @staticmethod
    def _new_revision(
        connector: Connector, number: int, parsed: ParsedSchema, actor: str, now: datetime
    ) -> ConnectorRevision:
        return ConnectorRevision(
            connector_id=connector.id,
            number=number,
            target_name=new_target_name(),
            schema_sha256=parsed.sha256,
            server_url=parsed.server_url,
            operations=parsed.operations,
            web_hosts=parsed.web_hosts,
            status=RevisionStatus.CREATING,
            created_by=actor,
            created_at=now,
        )

    def _store_key(self, backend: ToolBackend, connector: Connector, api_key: str) -> Credential:
        try:
            return backend.put_credential(connector.tenant_id, connector.id, api_key)
        except ToolBackendError as exc:
            raise ConnectorBuildError(str(exc)) from None

    def _build(
        self,
        backend: ToolBackend,
        connector: Connector,
        revision: ConnectorRevision,
        schema: str,
        credential: Credential | None,
    ) -> None:
        try:
            target_id = backend.create_target(connector, revision, schema, credential)
        except ToolBackendError as exc:
            self._repo.revision_failed(connector.tenant_id, connector.id, revision.number)
            raise ConnectorBuildError(f"The gateway rejected this revision: {exc}") from None
        self._repo.revision_ready(connector.tenant_id, connector.id, revision.number, target_id)

    def _in_use(self, tenant_id: str, pins: Sequence[Pin]) -> list[Pin]:
        retained: dict[str, frozenset[int]] = {}
        used: list[Pin] = []
        for pin in pins:
            if pin.agent_id not in retained:
                retained[pin.agent_id] = self._lifecycle.retained_versions(tenant_id, pin.agent_id)
            if pin.version in retained[pin.agent_id]:
                used.append(pin)
        return used
