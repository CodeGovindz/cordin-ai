"""Catalog connectors in a workspace: turn on, turn off, pin (Task 10b, ADR-0004b).

Owners turn a connector on (owner's choice 3 a); builders then attach its operations to
agents. Turning it on creates the connector version's gateway target if this is its
first use in the stage. Turning it off is refused while a live, previous or candidate
deployment uses it; versions that pinned it otherwise become `archived` (ADR-0005).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Protocol

from cordin.core.errors import AppError, ConflictError, NotFoundError, ServiceBusyError
from cordin.domain.agents import ToolRef
from cordin.domain.catalog import CATALOG, USER_GATEWAY_TOOL_NAME, CatalogConnector
from cordin.domain.compiler import UserGateway
from cordin.domain.lifecycle import PinnedTool
from cordin.integrations.agentcore_tools import ToolBackendError
from cordin.repositories.catalog import CatalogRepository, Enablement
from cordin.repositories.lifecycle import LifecycleRepository

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef


class CatalogConnectorNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("No such catalog connector.")


class CatalogUnavailableError(ServiceBusyError):
    code = "catalog_unavailable"

    def __init__(self, what: str = "Catalog connectors") -> None:
        super().__init__(f"{what} need the per-user tool gateway, which is not configured.")


class CatalogBuildError(AppError):
    status_code = HTTPStatus.BAD_GATEWAY
    code = "connector_build_failed"


class CatalogInUseError(ConflictError):
    code = "connector_in_use"

    def __init__(self, agent_ids: Sequence[str]) -> None:
        super().__init__(
            "Agents with a live, previous or candidate deployment use this connector: "
            + ", ".join(sorted(agent_ids))
        )


class InvalidCatalogToolsError(AppError):
    status_code = HTTPStatus.UNPROCESSABLE_ENTITY
    code = "invalid_tools"


class UserToolBackend(Protocol):
    @property
    def gateway(self) -> UserGateway: ...

    @property
    def portal_url(self) -> str: ...

    def available(self, connector: CatalogConnector) -> bool: ...

    def ensure_target(self, connector: CatalogConnector) -> str: ...


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    connector: CatalogConnector
    available: bool  # Cordin has an OAuth app for it in this stage
    enablement: Enablement | None


class CatalogService:
    def __init__(
        self,
        repo: CatalogRepository,
        lifecycle: LifecycleRepository,
        backend: UserToolBackend | None,
    ) -> None:
        self._repo = repo
        self._lifecycle = lifecycle
        self._backend = backend

    @property
    def portal_url(self) -> str | None:
        return self._backend.portal_url if self._backend is not None else None

    @property
    def user_gateway(self) -> UserGateway | None:
        return self._backend.gateway if self._backend is not None else None

    def _need_backend(self) -> UserToolBackend:
        if self._backend is None:
            raise CatalogUnavailableError()
        return self._backend

    @staticmethod
    def _connector(catalog_id: str) -> CatalogConnector:
        connector = CATALOG.get(catalog_id)
        if connector is None:
            raise CatalogConnectorNotFoundError()
        return connector

    def entries(self, tenant_id: str) -> list[CatalogEntry]:
        enabled = self._repo.enabled(tenant_id)
        return [
            CatalogEntry(
                connector=c,
                available=self._backend is not None and self._backend.available(c),
                enablement=enabled.get(c.id),
            )
            for c in CATALOG.values()
        ]

    def enable(self, tenant_id: str, catalog_id: str, *, actor: str) -> CatalogEntry:
        connector = self._connector(catalog_id)
        backend = self._need_backend()
        if not backend.available(connector):
            raise CatalogUnavailableError(connector.name)
        try:
            backend.ensure_target(connector)
        except ToolBackendError as exc:
            raise CatalogBuildError(f"The gateway refused {connector.name}: {exc}") from None
        self._repo.enable(tenant_id, catalog_id, actor=actor)
        return next(e for e in self.entries(tenant_id) if e.connector.id == catalog_id)

    def disable(self, tenant_id: str, catalog_id: str, *, actor: str) -> None:
        self._connector(catalog_id)
        enablement = self._repo.enabled(tenant_id).get(catalog_id)
        if enablement is None:
            return  # already off
        pins = self._repo.pins(tenant_id, catalog_id)
        retained: dict[str, frozenset[int]] = {}
        in_use: set[str] = set()
        for pin in pins:
            if pin.agent_id not in retained:
                retained[pin.agent_id] = self._lifecycle.retained_versions(tenant_id, pin.agent_id)
            if pin.version in retained[pin.agent_id]:
                in_use.add(pin.agent_id)
        if in_use:
            raise CatalogInUseError(sorted(in_use))
        self._repo.disable(tenant_id, catalog_id, actor=actor, pins_seen=enablement.pin_count)
        for pin in pins:
            self._lifecycle.archive_version(tenant_id, pin.agent_id, pin.version)
            self._repo.delete_pin(tenant_id, catalog_id, pin.agent_id, pin.version)

    # ------------------------------------------------------------------ pinning

    def pin(self, tenant_id: str, refs: Sequence[ToolRef]) -> list[PinnedTool]:
        refs = [r for r in refs if r.catalog is not None]
        if not refs:
            return []
        backend = self._need_backend()
        enabled = self._repo.enabled(tenant_id)
        pinned: list[PinnedTool] = []
        for ref in refs:
            connector = CATALOG.get(ref.catalog or "")
            if connector is None:
                raise InvalidCatalogToolsError(f"No catalog connector {ref.catalog}.")
            if connector.id not in enabled:
                raise InvalidCatalogToolsError(
                    f"{connector.name} is not turned on in this workspace; an owner can turn it on."
                )
            missing = [op for op in ref.operations if connector.operation(op) is None]
            if missing:
                raise InvalidCatalogToolsError(
                    f"{connector.name} has no operation " + ", ".join(missing)
                )
            try:
                target_id = backend.ensure_target(connector)
            except ToolBackendError as exc:
                raise CatalogBuildError(f"The gateway refused {connector.name}: {exc}") from None
            pinned.append(
                PinnedTool(
                    gateway=USER_GATEWAY_TOOL_NAME,
                    connector_id=connector.id,
                    revision=connector.version,
                    target_name=connector.target_name,
                    target_id=target_id,
                    schema_sha256=connector.schema_sha256,
                    operations=sorted(ref.operations),
                )
            )
        return pinned

    def pin_items(
        self, tenant_id: str, agent_id: str, pinned: Sequence[PinnedTool]
    ) -> "Callable[[int], list[TransactWriteItemTypeDef]]":
        mine = [p for p in pinned if p.gateway == USER_GATEWAY_TOOL_NAME]
        return lambda version: self._repo.pin_items(tenant_id, agent_id, version, mine)
