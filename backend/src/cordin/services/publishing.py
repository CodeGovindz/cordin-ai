"""Versions, publishing, approval and rollback (ADR-0005).

Publishing builds the version (`Builder`), then waits for approval. A workspace that does
not require approval approves at once, recording the publisher as a self-approver. One
that does needs an owner other than the publisher.

Until Task 9, the only builder is `LocalBuilder`: it produces the manifest straight
away, and published versions run on the local Strands runner. Task 9 adds the
AgentCore Harness builder, which builds asynchronously on the `candidate` endpoint.
"""

import logging
from typing import Protocol

from cordin.core.errors import ForbiddenError
from cordin.domain.agents import Agent
from cordin.domain.lifecycle import AgentVersion, Deployment, DeploymentState, Manifest, Pointer
from cordin.domain.models import find_capability
from cordin.domain.workspaces import Permission, Role, allows
from cordin.repositories.agents import AgentRepository, RevisionMismatchError
from cordin.repositories.lifecycle import LifecycleChangedError, LifecycleRepository
from cordin.repositories.workspaces import WorkspaceNotFoundError, WorkspaceRepository

logger = logging.getLogger("cordin.services.publishing")


class SelfApprovalError(ForbiddenError):
    code = "self_approval_not_allowed"

    def __init__(self) -> None:
        super().__init__("This workspace requires approval by an owner other than the publisher.")


class PublishedAgentDeleteError(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Only owners can delete an agent that is published.")


class Builder(Protocol):
    @property
    def name(self) -> str: ...

    def build(self, deployment: Deployment, version: AgentVersion) -> Manifest: ...


class LocalBuilder:
    """Nothing to build: published versions run on the local runner (until Task 9)."""

    name = "local"

    def build(self, deployment: Deployment, version: AgentVersion) -> Manifest:
        model = version.spec.model
        capability = find_capability(model.provider, model.model_id)
        if capability is None:
            raise LookupError(f"no capability entry for {model.model_id}")
        return Manifest(
            builder=self.name,
            version=version.number,
            draft_revision=version.draft_revision,
            spec_hash=version.spec_hash,
            model_provider=model.provider,
            model_id=model.model_id,
            model_price_checked_on=capability.price_checked_on.isoformat(),
        )


class PublishingService:
    def __init__(
        self,
        agents: AgentRepository,
        lifecycle: LifecycleRepository,
        workspaces: WorkspaceRepository,
        builder: Builder,
    ) -> None:
        self._agents = agents
        self._lifecycle = lifecycle
        self._workspaces = workspaces
        self._builder = builder

    def create_version(
        self, tenant_id: str, agent_id: str, *, expected_revision: int, actor: str
    ) -> AgentVersion:
        agent = self._agents.get(tenant_id, agent_id)
        if agent.revision != expected_revision:
            raise RevisionMismatchError(agent.revision)
        return self._lifecycle.create_version(
            agent, expected_revision=expected_revision, actor=actor
        )

    def publish(self, tenant_id: str, agent_id: str, version: int, *, actor: str) -> Deployment:
        deployment = self._lifecycle.start_deployment(tenant_id, agent_id, version, actor=actor)
        snapshot = self._lifecycle.version(tenant_id, agent_id, version)
        try:
            manifest = self._builder.build(deployment, snapshot)
        except Exception as exc:
            logger.exception("build failed", extra={"deployment_id": deployment.id})
            self._lifecycle.mark_build_failed(
                tenant_id, agent_id, deployment, f"{self._builder.name} build failed"
            )
            return deployment.model_copy(
                update={"state": DeploymentState.BUILD_FAILED, "reason": type(exc).__name__}
            )
        built = self._lifecycle.mark_built(tenant_id, agent_id, deployment.id, manifest)
        if self._requires_approval(tenant_id):
            return built
        try:
            return self._lifecycle.approve(tenant_id, agent_id, deployment.id, approver=actor)
        except LifecycleChangedError:
            # Approval was switched on (or the pointer moved) since the check above. The
            # transaction refused the self-approval; the deployment waits for an owner.
            return self._lifecycle.deployment(tenant_id, agent_id, deployment.id)

    def approve(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str
    ) -> Deployment:
        deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
        if deployment.publisher == actor and self._requires_approval(tenant_id):
            raise SelfApprovalError()
        # The repository re-checks the setting in the same transaction as the approval.
        return self._lifecycle.approve(tenant_id, agent_id, deployment_id, approver=actor)

    def reject(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str, reason: str | None
    ) -> Deployment:
        return self._lifecycle.reject(
            tenant_id, agent_id, deployment_id, actor=actor, reason=reason
        )

    def rollback(self, tenant_id: str, agent_id: str, *, actor: str) -> Pointer:
        self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
        return self._lifecycle.rollback(tenant_id, agent_id, actor=actor)

    def delete_agent(self, tenant_id: str, agent_id: str, *, actor: str, role: Role) -> None:
        agent: Agent = self._agents.get(tenant_id, agent_id)
        published = self._lifecycle.pointer(tenant_id, agent.id).live is not None
        if published and not allows(role, Permission.AGENT_DELETE_PUBLISHED):
            raise PublishedAgentDeleteError()
        self._lifecycle.delete_agent(tenant_id, agent.id, actor=actor, published=published)

    def _requires_approval(self, tenant_id: str) -> bool:
        workspace = self._workspaces.get(tenant_id)
        if workspace is None:
            raise WorkspaceNotFoundError()
        return workspace.require_approval
