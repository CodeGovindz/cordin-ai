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
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from cordin.core.errors import ConflictError, ForbiddenError
from cordin.domain.builtins import BuiltinTool
from cordin.domain.drift import DriftFinding
from cordin.domain.evaluation import CaseResult, EvalCase, Evaluation, Score, unique_names
from cordin.domain.lifecycle import (
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    Job,
    JobKind,
    Manifest,
    Pointer,
    VersionStatus,
    build_job_id,
    evaluate_job_id,
    promote_job_id,
    score_job_id,
)
from cordin.domain.models import find_capability
from cordin.domain.workspaces import Permission, Role, allows
from cordin.repositories.agents import AgentRepository, RevisionMismatchError
from cordin.repositories.lifecycle import (
    DeploymentNotFoundError,
    LifecycleChangedError,
    LifecycleRepository,
)
from cordin.repositories.run_texts import RunTextRepository
from cordin.repositories.workspaces import WorkspaceNotFoundError, WorkspaceRepository

if TYPE_CHECKING:
    from cordin.services.tools import ToolPinner

logger = logging.getLogger("cordin.services.publishing")

Heartbeat = Callable[[], None]  # renews the job's lease; raises LeaseLostError
_LEASE: Final = timedelta(seconds=120)
# A build, promotion or score still unfinished after this many starts is given up.
MAX_ATTEMPTS: Final = 3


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


class CasesNeedMemberError(ConflictError):
    code = "test_cases_need_member"

    def __init__(self) -> None:
        super().__init__(
            "Test cases cannot run for an agent with per-user connectors: no member is "
            "signed in during the build. Remove the test cases or the connector."
        )


class EvaluationUnavailableError(ConflictError):
    code = "evaluation_unavailable"

    def __init__(self) -> None:
        super().__init__("This version has test cases, which cannot be run here.")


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
    """What deleting an agent or removing a member must also remove (Tasks 13, 15)."""

    def forget_agent(self, agent_id: str) -> None: ...

    def forget_member(self, agent_id: str, member: str) -> None: ...


class Evaluator(Protocol):
    """Runs a version's test cases against its built deployment (Task 14)."""

    def run(
        self, deployment: Deployment, version: AgentVersion, heartbeat: Heartbeat
    ) -> list[CaseResult]: ...


class Scorer(Protocol):
    """A quality score for one case's run. It returns a note instead of raising."""

    def score(
        self,
        harness_id: str,
        session_id: str,
        expect: str,
        started: datetime,
        finished: datetime,
        heartbeat: Heartbeat,
    ) -> Score: ...


@dataclass(frozen=True, slots=True)
class Report:
    deployment: Deployment
    evaluation: Evaluation | None
    runs: int  # invocations of this deployment
    failed_runs: int
    cost_micro_usd: int
    scoring: bool  # quality scores still to come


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

    def record_for(self, agent_id: str) -> HarnessRecord | None:
        """The names `build` will use, before anything exists in AWS."""
        ...

    def retain_logs(self, manifest: Manifest) -> None:
        """Limit how long logs written since the build are kept."""
        ...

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


def _not_run(version: AgentVersion, why: str) -> list[CaseResult]:
    return [
        CaseResult(name=case.name, passed=False, failures=[why], expect=case.expect)
        for case in version.cases
    ]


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

    def record_for(self, agent_id: str) -> HarnessRecord | None:
        return None

    def retain_logs(self, manifest: Manifest) -> None:
        return None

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
        texts: RunTextRepository | None = None,
    ) -> None:
        self._texts = texts
        self._agents = agents
        self._lifecycle = lifecycle
        self._workspaces = workspaces
        self._builder = builder
        self._tools = tools
        self._memory = memory
        self.runner: JobRunner = InlineJobRunner(self)
        # Set once the run service exists (main.py), like `runner`.
        self.evaluator: Evaluator | None = None
        self.scorer: Scorer | None = None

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
        cases = self._lifecycle.cases(tenant_id, agent_id)
        if not agent.spec.tools:
            return self._lifecycle.create_version(
                agent, expected_revision=expected_revision, actor=actor, cases=cases
            )
        if self._tools is None:
            raise ToolsUnavailableError()
        pinned = self._tools.pin(tenant_id, agent.spec.tools)
        return self._lifecycle.create_version(
            agent,
            expected_revision=expected_revision,
            actor=actor,
            tools=pinned,
            cases=cases,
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
        found = self._lifecycle.version(tenant_id, agent_id, version)
        if found.status is VersionStatus.ACTIVE and found.tools and self._tools is not None:
            self._tools.check_addresses(tenant_id, found.tools)
        if self._memory is None and found.spec.memory:
            raise MemoryNotAvailableError()
        if found.cases:
            if found.uses_user_tools:
                raise CasesNeedMemberError()
            if self.evaluator is None:
                raise EvaluationUnavailableError()
        deployment = self._lifecycle.start_deployment(tenant_id, agent_id, version, actor=actor)
        job = self._lifecycle.job(build_job_id(deployment.id))
        if job is not None:
            self.runner.submit(job)
        return self._lifecycle.deployment(tenant_id, agent_id, deployment.id)

    def cases(self, tenant_id: str, agent_id: str) -> list[EvalCase]:
        self._agents.get(tenant_id, agent_id)  # 404 for an unknown agent
        return self._lifecycle.cases(tenant_id, agent_id)

    def put_cases(
        self, tenant_id: str, agent_id: str, cases: Sequence[EvalCase], *, actor: str
    ) -> list[EvalCase]:
        """Replace the draft's test cases; versions created from now on copy them."""
        self._agents.get(tenant_id, agent_id)
        unique_names(cases)
        self._lifecycle.put_cases(tenant_id, agent_id, cases, actor=actor)
        return list(cases)

    def override(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str, reason: str
    ) -> Deployment:
        """An owner lets a version that failed its cases go on, with a reason. Where
        approval is required, it still needs it."""
        self._lifecycle.override(tenant_id, agent_id, deployment_id, actor=actor, reason=reason)
        if not self._requires_approval(tenant_id):
            try:
                self._lifecycle.approve(tenant_id, agent_id, deployment_id, approver=actor)
            except LifecycleChangedError:
                pass  # approval was switched on meanwhile: it waits for an owner
            else:
                self._submit_promotion(deployment_id)
        return self._lifecycle.deployment(tenant_id, agent_id, deployment_id)

    def report(self, tenant_id: str, agent_id: str, deployment_id: str) -> Report:
        self._agents.get(tenant_id, agent_id)
        deployment = self._lifecycle.deployment(tenant_id, agent_id, deployment_id)
        runs, failed, cost = self._lifecycle.run_totals(tenant_id, agent_id, deployment_id)
        return Report(
            deployment=deployment,
            evaluation=self._lifecycle.evaluation(tenant_id, agent_id, deployment_id),
            runs=runs,
            failed_runs=failed,
            cost_micro_usd=cost,
            scoring=self._lifecycle.job(score_job_id(deployment_id)) is not None,
        )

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

    @property
    def remembers(self) -> bool:
        """Whether there is long-term memory to clean up."""
        return self._memory is not None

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
        if self._texts is not None:
            try:
                self._texts.delete_agent(tenant_id, agent.id)
            except (BotoCoreError, ClientError):
                # The agent is gone already; what is left expires in 30 days.
                logger.exception("failed to delete run texts", extra={"agent_id": agent.id})
        if cleanup is not None:
            self.runner.submit(cleanup)

    # ------------------------------------------------------------------ jobs

    def run_job(self, job: Job, heartbeat: Heartbeat) -> list[Job]:
        """Do one job. Returns the jobs it started (a promotion after an automatic
        approval). Builder failures end the deployment as `build_failed`; anything else
        propagates and leaves the job for a later attempt."""
        if job.kind is JobKind.FORGET_MEMBER:
            self._forget_member(job, heartbeat)
            return []
        if job.kind is JobKind.CLEANUP:
            if job.harness is not None:
                self._builder.cleanup(job.harness, heartbeat)
            if self._memory is not None:
                self._memory.forget_agent(job.agent_id)  # a failure keeps the job
            self._lifecycle.finish_job(job.id)
            return []
        if job.deployment_id is None:
            raise ValueError(f"job {job.id} has no deployment")
        if job.kind is JobKind.SCORE and job.attempts > MAX_ATTEMPTS:
            self._lifecycle.finish_job(job.id)  # scores decide nothing
            return []
        try:
            deployment = self._lifecycle.deployment(job.tenant_id, job.agent_id, job.deployment_id)
        except DeploymentNotFoundError:
            if job.kind is not JobKind.SCORE:
                raise
            self._lifecycle.finish_job(job.id)  # its agent was deleted meanwhile
            return []
        if job.kind in (JobKind.BUILD, JobKind.PROMOTE) and job.attempts > MAX_ATTEMPTS:
            self._give_up(job, deployment)
            return []
        if job.kind is JobKind.BUILD:
            return self._build(job, deployment, heartbeat)
        if job.kind is JobKind.EVALUATE:
            return self._evaluate(job, deployment, heartbeat)
        if job.kind is JobKind.SCORE:
            return self._score(job, deployment, heartbeat)
        return self._promote(job, deployment, heartbeat)

    def _give_up(self, job: Job, deployment: Deployment) -> None:
        """A job that kept being cut off would otherwise run again for ever."""
        expected = (
            DeploymentState.BUILDING if job.kind is JobKind.BUILD else DeploymentState.PROMOTING
        )
        if deployment.state is not expected:
            self._lifecycle.finish_job(job.id)
            return
        logger.error("giving up on a job", extra={"job_id": job.id})
        self._lifecycle.mark_build_failed(
            deployment.tenant_id,
            deployment.agent_id,
            deployment,
            f"{self._builder.name} {job.kind.value} did not finish",
        )

    def _forget_member(self, job: Job, heartbeat: Heartbeat) -> None:
        """A failure keeps the job, and the next start tries again."""
        if self._memory is not None and job.member is not None:
            cursor: str | None = None
            while True:
                page = self._agents.list(job.tenant_id, limit=100, cursor=cursor)
                for agent in page.items:
                    heartbeat()
                    self._memory.forget_member(agent.id, job.member)
                cursor = page.next_cursor
                if cursor is None:
                    break
        self._lifecycle.finish_job(job.id)

    def _build(self, job: Job, deployment: Deployment, heartbeat: Heartbeat) -> list[Job]:
        t, a = deployment.tenant_id, deployment.agent_id
        if deployment.state is not DeploymentState.BUILDING:
            self._lifecycle.finish_job(job.id)  # already moved on; nothing left to do
            return []
        version = self._lifecycle.version(t, a, deployment.version)
        existing = self._lifecycle.harness(t, a)
        self._release(t, a, existing, heartbeat)  # what a rejected or failed build left
        if existing is None:
            # Recorded before AWS is touched: a build that fails part way has made a
            # role and maybe a tool policy, and deleting the agent must remove them.
            existing = self._builder.record_for(a)
            if existing is not None:
                self._lifecycle.put_harness(t, a, existing)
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
        self._lifecycle.mark_built(t, a, deployment.id, manifest, evaluate=bool(version.cases))
        if version.cases:
            evaluate = self._lifecycle.job(evaluate_job_id(deployment.id))
            return [evaluate] if evaluate is not None else []
        return self._after_build(deployment)

    def _evaluate(self, job: Job, deployment: Deployment, heartbeat: Heartbeat) -> list[Job]:
        """Run the test cases. Anything that goes wrong fails the gate, so a deployment
        never stays stuck here."""
        t, a = deployment.tenant_id, deployment.agent_id
        if deployment.state is not DeploymentState.EVALUATING:
            self._lifecycle.finish_job(job.id)
            return []
        version = self._lifecycle.version(t, a, deployment.version)
        started = datetime.now(UTC)
        try:
            if job.attempts > 1:
                # Cases may call tools that write: they are never run a second time.
                results = _not_run(version, "the test run was interrupted; publish again")
            elif self.evaluator is None:
                raise EvaluationUnavailableError()
            else:
                results = self.evaluator.run(deployment, version, heartbeat)
        except LeaseLostError:
            raise
        except Exception:
            logger.exception("evaluation failed", extra={"deployment_id": deployment.id})
            results = _not_run(version, "the test run could not be completed")
        if deployment.manifest is not None:
            try:
                self._builder.retain_logs(deployment.manifest)
            except Exception:
                logger.exception("setting log retention failed", extra={"agent_id": a})
        passed = all(r.passed for r in results)
        score = self.scorer is not None and any(r.session_id and r.expect for r in results)
        self._lifecycle.finish_evaluation(
            t,
            a,
            Evaluation(
                deployment_id=deployment.id,
                version=deployment.version,
                passed=passed,
                cases=results,
                started_at=started,
                finished_at=datetime.now(UTC),
            ),
            score=score,
        )
        follow_ups = self._after_build(deployment) if passed else []
        scoring = self._lifecycle.job(score_job_id(deployment.id)) if score else None
        return follow_ups + ([scoring] if scoring is not None else [])

    def _score(self, job: Job, deployment: Deployment, heartbeat: Heartbeat) -> list[Job]:
        """Add quality scores to a finished evaluation. They decide nothing."""
        t, a = deployment.tenant_id, deployment.agent_id
        evaluation = self._lifecycle.evaluation(t, a, deployment.id)
        manifest = deployment.manifest
        if self.scorer is None or evaluation is None or manifest is None:
            self._lifecycle.finish_job(job.id)
            return []
        cases = list(evaluation.cases)
        for index, case in enumerate(cases):
            if not case.session_id or not case.expect or case.score is not None:
                continue
            score = self.scorer.score(
                manifest.harness_id or "",
                case.session_id,
                case.expect,
                evaluation.started_at,
                evaluation.finished_at,
                heartbeat,
            )
            cases[index] = case.model_copy(update={"score": score})
            self._lifecycle.set_scores(t, a, deployment.id, cases)
        self._lifecycle.finish_job(job.id)
        return []

    def _after_build(self, deployment: Deployment) -> list[Job]:
        """Approve at once where the workspace does not require approval."""
        t, a = deployment.tenant_id, deployment.agent_id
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


def run_claimed(
    service: PublishingService,
    lifecycle: LifecycleRepository,
    job_id: str,
    *,
    owner: str,
    clock: Callable[[], datetime],
) -> list[Job]:
    """Run a job under a lease, and return the jobs it started. Nothing happens when
    another worker holds it or it is already finished."""
    if not lifecycle.claim_job(job_id, owner=owner, until=clock() + _LEASE, start=True):
        logger.info("job is finished or leased elsewhere", extra={"job_id": job_id})
        return []
    job = lifecycle.job(job_id)  # with this attempt counted
    if job is None:
        return []

    def heartbeat() -> None:
        if not lifecycle.claim_job(job_id, owner=owner, until=clock() + _LEASE):
            raise LeaseLostError(job_id)

    try:
        return service.run_job(job, heartbeat)
    except LeaseLostError:
        logger.warning("lost the lease on a job", extra={"job_id": job_id})
        return []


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
        for follow_up in run_claimed(
            self._service, self._lifecycle, job.id, owner=self._owner, clock=self._clock
        ):
            self._queue.put(follow_up)
