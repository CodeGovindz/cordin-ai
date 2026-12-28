"""The workspace audit log (ADR-0005, Task 7).

Each entry is written in the same DynamoDB transaction as the change it records, so a
change cannot happen without its entry. Entries are append-only and expire after 400
days. `actor` is the Cognito sub of the person who made the change.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

AUDIT_RETENTION: Final = timedelta(days=400)

DetailValue = str | int | bool | None


class AuditAction(StrEnum):
    MEMBER_ROLE_CHANGED = "member.role_changed"
    MEMBER_REMOVED = "member.removed"
    INVITE_CREATED = "invite.created"
    INVITE_REVOKED = "invite.revoked"
    INVITE_ACCEPTED = "invite.accepted"
    SETTINGS_CHANGED = "workspace.settings_changed"
    BUDGET_CHANGED = "workspace.budget_changed"
    AGENT_DELETED = "agent.deleted"
    VERSION_CREATED = "version.created"
    DEPLOYMENT_STARTED = "deployment.started"
    DEPLOYMENT_BUILD_FAILED = "deployment.build_failed"
    DEPLOYMENT_APPROVED = "deployment.approved"
    DEPLOYMENT_REJECTED = "deployment.rejected"
    ROLLED_BACK = "agent.rolled_back"
    TEST_CASES_CHANGED = "agent.test_cases_changed"
    DEPLOYMENT_EVALUATED = "deployment.evaluated"
    DEPLOYMENT_OVERRIDDEN = "deployment.overridden"
    APIKEY_CREATED = "apikey.created"
    APIKEY_REVOKED = "apikey.revoked"
    CONNECTOR_CREATED = "connector.created"
    CONNECTOR_REVISED = "connector.revised"
    CONNECTOR_KEY_CHANGED = "connector.key_changed"
    CONNECTOR_DELETED = "connector.deleted"
    CONNECTOR_BLOCKED = "connector.blocked"
    CONNECTOR_UNBLOCKED = "connector.unblocked"
    DOCUMENT_UPLOADED = "document.uploaded"
    DOCUMENT_DELETED = "document.deleted"
    CATALOG_ENABLED = "catalog.enabled"
    CATALOG_DISABLED = "catalog.disabled"


@dataclass(frozen=True, slots=True)
class AuditEvent:
    workspace_id: str
    action: AuditAction
    actor: str
    target: str  # the ID the action was about: a user sub, invite, agent or deployment
    at: datetime
    details: Mapping[str, DetailValue] = field(default_factory=dict)
