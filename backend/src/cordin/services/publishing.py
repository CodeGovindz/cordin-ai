"""Versions, publishing, approval, rollback and the publish worker (ADR-0005, ADR-0009).

Publishing is asynchronous. Every step that touches AWS is a durable job (`Job`),
written in the same transaction as the state change that needs it:

1. publish: the deployment starts `building`, with a BUILD job. The builder creates the
   deployment's own harness, and the deployment waits for approval.
2. approval (at once, as a self-approval, when the workspace does not require it): the
   deployment is `promoting`, with a PROMOTE job. The builder checks that the harness is
   still as built, then the pointer flips. Harnesses of deployments that are no longer
   live, previous or candidate are deleted.
3. agent deletion: a CLEANUP job deletes the harnesses, the role and the log groups.

A `JobRunner` runs jobs. `InlineJobRunner` runs them within the request (tests, and the
local builder). `BackgroundJobRunner` runs them on worker threads with a lease per job,
and resumes unfinished jobs when the backend starts.
"""

import logging
import queue
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

from cordin.core.errors import ConflictError, ForbiddenError
from cordin.domain.builtins import BuiltinTool
from cordin.domain.drift import DriftFinding
from cordin.domain.lifecycle import (
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    Job,
    JobKind,
    Manifest,
    Pointer,
    build_job_id,
    promote_job_id,
)
from cordin.domain.models import find_capability
from cordin.domain.workspaces import Permission, Role, allows
from cordin.repositories.agents import AgentRepository, RevisionMismatchError
from cordin.repositories.lifecycle import LifecycleChangedError, LifecycleRepository
from cordin.repositories.workspaces import WorkspaceNotFoundError, WorkspaceRepository

if TYPE_CHECKING:
    from cordin.services.tools import ToolPinner

logger = logging.getLogger("cordin.services.publishing")

Heartbeat = Callable[[], None]  # renews the job's lease; raises LeaseLostError
_LEASE: Final = timedelta(seconds=120)


class SelfApprovalError(ForbiddenError):
    code = "self_approval_not_allowed"

    def __init__(self) -> None:
        super().__init__("This workspace requires approval by an owner other than the publisher.")


class PublishedAgentDeleteError(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Only owners can delete an agent that is published.")


class DriftDetectedError(ConflictError):
    code = "drift_detected"

    def __init__(self, findings: Sequence[DriftFinding]) -> None:
        super().__init__(
            "AWS resources of this agent were changed outside Cordin: "
            + "; ".join(f"{f.resource} (expected {f.expected}, found {f.actual})" for f in findings)
            + ". Restore them, or delete the agent, before publishing."
        )


class ToolsUnavailableError(ConflictError):
    code = "tools_unavailable"

    def __init__(self) -> None:
        super().__init__("This agent uses connectors, which need the AgentCore publish target.")


class MemoryNotAvailableError(ConflictError):
    code = "memory_unavailable"

    def __init__(self) -> None:
        super().__init__("This version uses long-term memory, which is not configured.")


class LeaseLostError(Exception):
    """Another worker took the job over; stop without changing anything."""


# A version with its deployment, as the builder's drift check needs them.
DeployedVersion = tuple[Deployment, AgentVersion]


@dataclass(frozen=True, slots=True)
class Retained:
    """What the live, previous and candidate deployments of an agent still need."""

    versions: frozenset[int] = frozenset()
    deployments: frozenset[str] = frozenset()


class AgentMemory(Protocol):
    """What deleting an agent must also remove (Task 13)."""

    def forget_agent(self, agent_id: str) -> None: ...


class Builder(Protocol):
    """Turns a version into something that runs. Every method must be safe to repeat:
    a resumed job calls it again after a crash."""

    @property
    def name(self) -> str: ...

    def build(
        self,
        deployment: Deployment,
        version: AgentVersion,
        retained_models: frozenset[str],
        heartbeat: Heartbeat,
        *,
        retained_user_tools: bool = False,
        retained_builtins: frozenset[BuiltinTool] = frozenset(),
    ) -> tuple[Manifest, HarnessRecord | None]: ...

    def promote(self, deployment: Deployment, heartbeat: Heartbeat) -> Manifest: ...

    def cleanup(self, harness: HarnessRecord, heartbeat: Heartbeat) -> None: ...

    def release(
        self,
        harness: HarnessRecord | None,
        retained: Callable[[], Retained],
        heartbeat: Heartbeat,
    ) -> None:
        """Remove the harnesses and tool policies nothing retained needs. `retained`
        must be called after listing what exists: a deployment started meanwhile
        then counts."""
        ...

    def drift(
        self, harness: HarnessRecord | None, deployed: Sequence[DeployedVersion]
    ) -> list[DriftFinding]: ...


def base_manifest(builder: str, version: AgentVersion) -> Manifest:
    model = version.spec.model
    capability = find_capability(model.provider, model.model_id)
    if capability is None:
        raise LookupError(f"no capability entry for {model.model_id}")
    return Manifest(
        builder=builder,
        version=version.number,
        draft_revision=version.draft_revision,
        spec_hash=version.spec_hash,
        model_provider=model.provider,
        model_id=model.model_id,
        model_price_checked_on=capability.price_checked_on.isoformat(),
    )


class LocalBuilder:
    """Nothing to build: published versions run on the local Strands runner."""

    name = "local"

    def build(
        self,
        deployment: Deployment,
        version: AgentVersion,
        retained_models: frozenset[str],
        heartbeat: Heartbeat,
        *,
        retained_user_tools: bool = False,
        retained_builtins: frozenset[BuiltinTool] = frozenset(),
    ) -> tuple[Manifest, HarnessRecord | None]:
        return base_manifest(self.name, version), None

    def promote(self, deployment: Deployment, heartbeat: Heartbeat) -> Manifest:
        if deployment.manifest is None:
            raise LookupError("promoting a deployment that was never built")
        return deployment.manifest

    def cleanup(self, harness: HarnessRecord, heartbeat: Heartbeat) -> None:
        return None

    def release(
        self,
        harness: HarnessRecord | None,
        retained: Callable[[], Retained],
        heartbeat: Heartbeat,
    ) -> None:
        return None

    def drift(
        self, harness: HarnessRecord | None, deployed: Sequence[DeployedVersion]
    ) -> list[DriftFinding]:
        return []


class JobRunner(Protocol):
    def submit(self, job: Job) -> None: ...


class PublishingService:
    def __init__(
        self,
        agents: AgentRepository,
        lifecycle: LifecycleRepository,
        workspaces: WorkspaceRepository,
        builder: Builder,
        tools: "ToolPinner | None" = None,
        memory: AgentMemory | None = None,
    ) -> None:
        self._agents = agents
        self._lifecycle = lifecycle
        self._workspaces = workspaces
        self._builder = builder
        self._tools = tools
        self._memory = memory
        self.runner: JobRunner = InlineJobRunner(self)

    @property
    def builder(self) -> Builder:
        return self._builder

    # ------------------------------------------------------------------ requests

    def create_version(
        self, tenant_id: str, agent_id: str, *, expected_revision: int, actor: str
    ) -> AgentVersion:
        """Snapshot the draft, pinning the current revision of each connector it uses
        (ADR-0005). The same transaction checks that each revision is still current."""
        agent = self._agents.get(tenant_id, agent_id)
        if agent.revision != expected_revision:
            raise RevisionMismatchError(agent.revision)
        if not agent.spec.tools:
            return self._lifecycle.create_version(
                agent, expected_revision=expected_revision, actor=actor
            )
        if self._tools is None:
            raise ToolsUnavailableError()
        pinned = self._tools.pin(tenant_id, agent.spec.tools)
        return self._lifecycle.create_version(
            agent,
            expected_revision=expected_revision,
            actor=actor,
            tools=pinned,
            pin=self._tools.pin_items(tenant_id, agent.id, pinned),
        )

    def drift(self, tenant_id: str, agent_id: str) -> list[DriftFinding]:
        """Compare the live, previous and candidate deployments with AWS."""
        self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
        pointer = self._lifecycle.pointer(tenant_id, agent_id)
        deployed: list[DeployedVersion] = []
        for deployment_id in (pointer.live, pointer.previous, pointer.candidate):
            if deployment_id is None:
                continue
            deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
            if deployment.manifest is None:
                continue  # still building: nothing to compare yet
            version = self._lifecycle.version(tenant_id, agent_id, deployment.version)
            deployed.append((deployment, version))
        if not deployed:
            return []
        return self._builder.drift(self._lifecycle.harness(tenant_id, agent_id), deployed)

    def publish(self, tenant_id: str, agent_id: str, version: int, *, actor: str) -> Deployment:
        """Start a deployment, unless AWS has drifted from what the agent's retained
        deployments were built with (ADR-0005: D1 blocks publishing)."""
        blocking = [f for f in self.drift(tenant_id, agent_id) if f.blocking]
        if blocking:
            raise DriftDetectedError(blocking)
        if (
            self._memory is None
            and self._lifecycle.version(tenant_id, agent_id, version).spec.memory
        ):
            raise MemoryNotAvailableError()
        deployment = self._lifecycle.start_deployment(tenant_id, agent_id, version, actor=actor)
        job = self._lifecycle.job(build_job_id(deployment.id))
        if job is not None:
            self.runner.submit(job)
        return self._lifecycle.deployment(tenant_id, agent_id, deployment.id)

    def approve(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str
    ) -> Deployment:
        deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
        if deployment.publisher == actor and self._requires_approval(tenant_id):
            raise SelfApprovalError()
        # The repository re-checks the setting in the same transaction as the approval.
        self._lifecycle.approve(tenant_id, agent_id, deployment_id, approver=actor)
        self._submit_promotion(deployment_id)
        return self._lifecycle.deployment(tenant_id, agent_id, deployment_id)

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
        agent = self._agents.get(tenant_id, agent_id)
        published = self._lifecycle.pointer(tenant_id, agent.id).live is not None
        if published and not allows(role, Permission.AGENT_DELETE_PUBLISHED):
            raise PublishedAgentDeleteError()
        cleanup = self._lifecycle.delete_agent(
            tenant_id, agent.id, actor=actor, published=published
        )
        if cleanup is not None:
            self.runner.submit(cleanup)

    # ------------------------------------------------------------------ jobs

    def run_job(self, job: Job, heartbeat: Heartbeat) -> list[Job]:
        """Do one job. Returns the jobs it started (a promotion after an automatic
        approval). Builder failures end the deployment as `build_failed`; anything else
        propagates and leaves the job for a later attempt."""
        if job.kind is JobKind.CLEANUP:
            if job.harness is not None:
                self._builder.cleanup(job.harness, heartbeat)
            if self._memory is not None:
                self._memory.forget_agent(job.agent_id)  # a failure keeps the job
            self._lifecycle.finish_job(job.id)
            return []
        if job.deployment_id is None:
            raise ValueError(f"job {job.id} has no deployment")
        deployment = self._lifecycle.deployment(job.tenant_id, job.agent_id, job.deployment_id)
        if job.kind is JobKind.BUILD:
            return self._build(job, deployment, heartbeat)
        return self._promote(job, deployment, heartbeat)

    def _build(self, job: Job, deployment: Deployment, heartbeat: Heartbeat) -> list[Job]:
        t, a = deployment.tenant_id, deployment.agent_id
        if deployment.state is not DeploymentState.BUILDING:
            self._lifecycle.finish_job(job.id)  # already moved on; nothing left to do
            return []
        version = self._lifecycle.version(t, a, deployment.version)
        existing = self._lifecycle.harness(t, a)
        self._release(t, a, existing, heartbeat)  # what a rejected or failed build left
        try:
            manifest, record = self._builder.build(
                deployment,
                version,
                self._retained_models(t, a),
                heartbeat,
                retained_user_tools=self._retained_user_tools(t, a),
                retained_builtins=self._retained_builtins(t, a),
            )
        except LeaseLostError:
            raise
        except Exception:
            logger.exception("build failed", extra={"deployment_id": deployment.id})
            self._lifecycle.mark_build_failed(
                t, a, deployment, f"{self._builder.name} build failed"
            )
            return []
        if record is not None and record != existing:
            self._lifecycle.put_harness(t, a, record)
        self._lifecycle.mark_built(t, a, deployment.id, manifest)
        if self._requires_approval(t):
            return []
        try:
            self._lifecycle.approve(t, a, deployment.id, approver=deployment.publisher)
        except LifecycleChangedError:
            # Approval was switched on (or the pointer moved) after the check above: the
            # transaction refused the self-approval; the deployment waits for an owner.
            return []
        promote = self._lifecycle.job(promote_job_id(deployment.id))
        return [promote] if promote is not None else []

    def _promote(self, job: Job, deployment: Deployment, heartbeat: Heartbeat) -> list[Job]:
        t, a = deployment.tenant_id, deployment.agent_id
        if deployment.state is not DeploymentState.PROMOTING:
            self._lifecycle.finish_job(job.id)
            return []
        try:
            manifest = self._builder.promote(deployment, heartbeat)
        except LeaseLostError:
            raise
        except Exception:
            logger.exception("promotion failed", extra={"deployment_id": deployment.id})
            self._lifecycle.mark_build_failed(
                t, a, deployment, f"{self._builder.name} promotion failed"
            )
            return []
        self._lifecycle.finish_promotion(t, a, deployment.id, manifest)
        self._release(t, a, self._lifecycle.harness(t, a), heartbeat)  # the retired one
        return []

    def _release(
        self, tenant_id: str, agent_id: str, harness: HarnessRecord | None, heartbeat: Heartbeat
    ) -> None:
        """Remove harnesses and tool policies no retained deployment runs. A failure is
        logged and left for the next build or promotion, which repeats this step: a
        leftover harness receives no traffic, and a leftover policy grants only tools
        a retired version was approved to use."""
        if harness is None:
            return

        def retained() -> Retained:
            return Retained(
                versions=self._lifecycle.retained_versions(tenant_id, agent_id),
                deployments=self._lifecycle.retained_deployments(tenant_id, agent_id),
            )

        try:
            self._builder.release(harness, retained, heartbeat)
        except LeaseLostError:
            raise
        except Exception:
            logger.exception("releasing old resources failed", extra={"agent_id": agent_id})

    def _submit_promotion(self, deployment_id: str) -> None:
        job = self._lifecycle.job(promote_job_id(deployment_id))
        if job is not None:
            self.runner.submit(job)

    def _retained_user_tools(self, tenant_id: str, agent_id: str) -> bool:
        """Whether the live or previous version uses catalog connectors: the shared role
        must keep its token exchange while the new version is built (Task 10b)."""
        pointer = self._lifecycle.pointer(tenant_id, agent_id)
        for deployment_id in (pointer.live, pointer.previous):
            if deployment_id is None:
                continue
            deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
            if self._lifecycle.version(tenant_id, agent_id, deployment.version).uses_user_tools:
                return True
        return False

    def _retained_builtins(self, tenant_id: str, agent_id: str) -> frozenset[BuiltinTool]:
        """Built-in tools the live and previous versions use: the shared role keeps their
        grants (the hook, Code Interpreter) while the new version is built (Task 11)."""
        pointer = self._lifecycle.pointer(tenant_id, agent_id)
        found: set[BuiltinTool] = set()
        for deployment_id in (pointer.live, pointer.previous):
            if deployment_id is None:
                continue
            deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
            found |= self._lifecycle.version(tenant_id, agent_id, deployment.version).builtin_tools
        return frozenset(found)

    def _retained_models(self, tenant_id: str, agent_id: str) -> frozenset[str]:
        """Models the live and previous versions use: the shared execution role must
        keep allowing them while the new version is built (ADR-0009)."""
        pointer = self._lifecycle.pointer(tenant_id, agent_id)
        models: set[str] = set()
        for deployment_id in (pointer.live, pointer.previous):
            if deployment_id is None:
                continue
            manifest = self._lifecycle.deployment(tenant_id, agent_id, deployment_id).manifest
            if manifest is not None:
                models.add(manifest.model_id)
        return frozenset(models)

    def _requires_approval(self, tenant_id: str) -> bool:
        workspace = self._workspaces.get(tenant_id)
        if workspace is None:
            raise WorkspaceNotFoundError()
        return workspace.require_approval


# ---------------------------------------------------------------------- job runners


class InlineJobRunner:
    """Runs a job and its follow-ups before `submit` returns."""

    def __init__(self, service: PublishingService) -> None:
        self._service = service

    def submit(self, job: Job) -> None:
        pending = [job]
        while pending:
            pending += self._service.run_job(pending.pop(0), lambda: None)


class BackgroundJobRunner:
    """Worker threads with a lease per job (DynamoDB conditional writes), so two backend
    processes never work on the same job. `start` resumes every unfinished job."""

    def __init__(
        self,
        service: PublishingService,
        lifecycle: LifecycleRepository,
        *,
        clock: Callable[[], datetime],
        workers: int = 2,
    ) -> None:
        self._service = service
        self._lifecycle = lifecycle
        self._clock = clock
        self._workers = workers
        self._queue: queue.Queue[Job | None] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._owner = f"worker-{uuid.uuid4().hex[:12]}"

    def start(self) -> None:
        for _ in range(self._workers):
            thread = threading.Thread(target=self._work, name="publish-worker", daemon=True)
            thread.start()
            self._threads.append(thread)
        for job in self._lifecycle.pending_jobs():
            logger.info("resuming job", extra={"job_id": job.id})
            self._queue.put(job)

    def stop(self) -> None:
        for _ in self._threads:
            self._queue.put(None)
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads.clear()

    def submit(self, job: Job) -> None:
        self._queue.put(job)

    def _work(self) -> None:
        while (job := self._queue.get()) is not None:
            try:
                self._run(job)
            except Exception:
                # The job stays in the table; the next start resumes it.
                logger.exception("job failed", extra={"job_id": job.id})

    def _run(self, job: Job) -> None:
        if not self._lifecycle.claim_job(job.id, owner=self._owner, until=self._clock() + _LEASE):
            logger.info("job is leased by another worker", extra={"job_id": job.id})
            return

        def heartbeat() -> None:
            if not self._lifecycle.claim_job(
                job.id, owner=self._owner, until=self._clock() + _LEASE
            ):
                raise LeaseLostError(job.id)

        try:
            follow_ups = self._service.run_job(job, heartbeat)
        except LeaseLostError:
            logger.warning("lost the lease on a job", extra={"job_id": job.id})
            return
        for follow_up in follow_ups:
            self._queue.put(follow_up)
