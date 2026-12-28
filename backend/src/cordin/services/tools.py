"""Pinning an agent's tools, whichever kind of connector each one is (Tasks 10, 10b).

A spec's `tools` mix workspace connectors (shared credentials, the `tools` gateway) and
catalog connectors (each member's own account, the `user` gateway). Each service pins
its own; this keeps the spec's order and puts every check in one version transaction.
"""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from cordin.domain.agents import ToolRef
from cordin.domain.lifecycle import PinnedTool
from cordin.services.catalog import CatalogService
from cordin.services.connectors import ConnectorService

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef


class ToolPinner:
    def __init__(self, connectors: ConnectorService, catalog: CatalogService) -> None:
        self.connectors = connectors
        self.catalog = catalog

    def pin(self, tenant_id: str, refs: Sequence[ToolRef]) -> list[PinnedTool]:
        """The current revision or catalog version of each referenced connector, if it
        offers every listed operation. Raises an AppError naming the first problem."""
        by_key = {
            f"{p.gateway}:{p.connector_id}": p
            for p in (
                *self.connectors.pin(tenant_id, refs),
                *self.catalog.pin(tenant_id, refs),
            )
        }
        return [
            by_key[f"tools:{r.connector_id}" if r.connector_id else f"user:{r.catalog}"]
            for r in refs
        ]

    def check_addresses(self, tenant_id: str, pinned: Sequence[PinnedTool]) -> None:
        """Before publishing: the servers of pinned API connectors still resolve to
        public addresses only (they were checked when the connector was saved)."""
        self.connectors.check_addresses(tenant_id, pinned)

    def pin_items(
        self, tenant_id: str, agent_id: str, pinned: Sequence[PinnedTool]
    ) -> "Callable[[int], list[TransactWriteItemTypeDef]]":
        shared = self.connectors.pin_items(tenant_id, agent_id, pinned)
        own = self.catalog.pin_items(tenant_id, agent_id, pinned)
        return lambda version: [*shared(version), *own(version)]
