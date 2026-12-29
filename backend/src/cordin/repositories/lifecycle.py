"""Versions, deployments and the routing pointer of one agent (ADR-0005, ADR-0002).

All three live in the agent's own partition (`TENANT#<ws>#AGENT#<agent>`). Every state
change is one transaction that also:

- conditions on the pointer's `generation` (or on `last_version` for new versions), so
  concurrent publishes, approvals and rollbacks cannot interleave;
- conditions on each deployment's current state, so a deployment never skips a state;
- writes the audit entry.

A cancelled transaction is reported as a 409 the client can retry after reloading.
"""

import json
import secrets
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from pydantic import BaseModel

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.agents import Agent
from cordin.domain.audit import AuditAction, AuditEvent, DetailValue
from cordin.domain.evaluation import CaseResult, EvalCase, Evaluation
from cordin.domain.lifecycle import (
    MAX_VERSION,
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    Job,
    JobKind,
    Manifest,
    PinnedTool,
    Pointer,
    VersionStatus,
    build_job_id,
    evaluate_job_id,
    new_deployment_id,
    promote_job_id,
    score_job_id,
    spec_hash,
)
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    CASES_SK,
    DEPLOYMENT_SK_PREFIX,
    EVALUATION_SK_PREFIX,
    HARNESS_SK,
    JOB_SK_PREFIX,
    JOBS_PK,
    PK,
    POINTER_SK,
    SK,
    STATS_SK_PREFIX,
    VERSION_SK_PREFIX,
    WORKSPACE_SK,
    agent_life_pk,
    agent_sk,
    deployment_sk,
    evaluation_sk,
    job_sk,
    stats_sk,
    tenant_pk,
    version_sk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

_serializer: Final = TypeSerializer()
_deserializer: Final = TypeDeserializer()
_KEY_ATTRS: Final = frozenset({PK, SK, "entity"})

Key = dict[str, "AttributeValueTypeDef"]
Item = dict[str, "AttributeValueTypeDef"]


# ---------------------------------------------------------------------- errors


class VersionNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Version not found.")


class DeploymentNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Deployment not found.")


class DeploymentInProgressError(ConflictError):
    code = "deployment_in_progress"

    def __init__(self) -> None:
        super().__init__(
            "Another deployment of this agent is being built or waiting for approval. "
            "Approve or reject it first."
        )


class NotAwaitingApprovalError(ConflictError):
    code = "not_awaiting_approval"

    def __init__(self) -> None:
        super().__init__("This deployment is not waiting for approval.")


class NotEvaluationFailedError(ConflictError):
    code = "not_evaluation_failed"

    def __init__(self) -> None:
        super().__init__("Only a deployment that failed its test cases can be overridden.")


class NoPreviousDeploymentError(ConflictError):
    code = "no_previous_deployment"

    def __init__(self) -> None:
        super().__init__("There is no previous deployment to roll back to.")


class VersionArchivedError(ConflictError):
    code = "version_archived"

    def __init__(self) -> None:
        super().__init__("This version is archived. Create a new version from the draft.")


class TooManyVersionsError(ConflictError):
    code = "too_many_versions"

    def __init__(self) -> None:
        super().__init__(f"An agent can have at most {MAX_VERSION} versions.")


class LifecycleChangedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("This agent's publishing state changed. Reload and try again.")


# ---------------------------------------------------------------------- mapping


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _to_attr(value: Any) -> "AttributeValueTypeDef":
    # DynamoDB has no float type; round-trip through JSON so floats become Decimals.
    return _serializer.serialize(json.loads(json.dumps(value), parse_float=Decimal))


def _model_attrs(model: BaseModel) -> Item:
    return {k: _to_attr(v) for k, v in model.model_dump(mode="json").items() if v is not None}


def _model[M: BaseModel](cls: type[M], item: dict[str, Any]) -> M:
    data = {k: _plain(_deserializer.deserialize(v)) for k, v in item.items() if k not in _KEY_ATTRS}
    return cls.model_validate(data)


def _retry_wait_seconds(attempts: int) -> int:
    return 0 if attempts == 0 else int(min(60 * 2 ** min(attempts, 20), 86_400))


def _without_lease(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in ("lease_owner", "lease_until")}


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


def _canceled(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in (
        "TransactionCanceledException",
        "ConditionalCheckFailedException",
    )


class LifecycleRepository:
    def __init__(
        self,
        client: "DynamoDBClient",
        table_name: str,
        *,
        clock: Callable[[], datetime],
        jobs_partition: str = JOBS_PK,
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock
        # One partition holds every pending job; tests use their own.
        self._jobs = jobs_partition

    # ------------------------------------------------------------------ keys

    @staticmethod
    def _key(tenant_id: str, agent_id: str, sk: str) -> Key:
        return {PK: _s(agent_life_pk(tenant_id, agent_id)), SK: _s(sk)}

    # ------------------------------------------------------------------ reads

    def _get(self, key: Key) -> dict[str, Any] | None:
        item = self._client.get_item(TableName=self._table, Key=key, ConsistentRead=True).get(
            "Item"
        )
        return dict(item) if item else None

    def pointer(self, tenant_id: str, agent_id: str) -> Pointer:
        item = self._get(self._key(tenant_id, agent_id, POINTER_SK))
        return _model(Pointer, item) if item else Pointer()

    def version(self, tenant_id: str, agent_id: str, number: int) -> AgentVersion:
        item = self._get(self._key(tenant_id, agent_id, version_sk(number)))
        if item is None:
            raise VersionNotFoundError()
        return _model(AgentVersion, item)

    def versions(
        self, tenant_id: str, agent_id: str, *, limit: int, before: int | None = None
    ) -> list[AgentVersion]:
        """Newest first. `before` is the lowest number of the previous page."""
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {
                ":pk": _s(agent_life_pk(tenant_id, agent_id)),
                ":prefix": _s(VERSION_SK_PREFIX),
            },
            "ScanIndexForward": False,
            "Limit": limit,
            "ConsistentRead": True,
        }
        if before is not None:
            params["ExclusiveStartKey"] = self._key(tenant_id, agent_id, version_sk(before))
        return [_model(AgentVersion, i) for i in self._client.query(**params).get("Items", [])]

    def deployment(self, tenant_id: str, agent_id: str, deployment_id: str) -> Deployment:
        item = self._get(self._key(tenant_id, agent_id, deployment_sk(deployment_id)))
        if item is None:
            raise DeploymentNotFoundError()
        return _model(Deployment, item)

    def deployments(self, tenant_id: str, agent_id: str) -> list[Deployment]:
        """Newest first."""
        found = [
            _model(Deployment, i)
            for i in self._query_all(agent_life_pk(tenant_id, agent_id), DEPLOYMENT_SK_PREFIX)
        ]
        return sorted(found, key=lambda d: d.created_at, reverse=True)

    def _query_all(self, pk: str, prefix: str) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {":pk": _s(pk), ":prefix": _s(prefix)},
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.query(**params)
            yield from resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    # ------------------------------------------------------------------ versions

    def create_version(
        self,
        agent: Agent,
        *,
        expected_revision: int,
        actor: str,
        tools: Sequence[PinnedTool] = (),
        cases: Sequence[EvalCase] = (),
        pin: "Callable[[int], list[TransactWriteItemTypeDef]] | None" = None,
    ) -> AgentVersion:
        """Snapshot the draft with its pinned tools. Fails if the draft is no longer at
        `expected_revision`. `pin` gives the connector repository's items for the same
        transaction (each pinned revision is still current; the pins are recorded)."""
        pointer = self.pointer(agent.tenant_id, agent.id)
        number = pointer.last_version + 1
        if number > MAX_VERSION:
            raise TooManyVersionsError()
        now = self._clock()
        version = AgentVersion(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            number=number,
            spec=agent.spec,
            spec_hash=spec_hash(agent.spec),
            draft_revision=expected_revision,
            created_by=actor,
            created_at=now,
            tools=list(tools),
            cases=list(cases),
        )
        pointer_key = self._key(agent.tenant_id, agent.id, POINTER_SK)
        if pointer.last_version == 0:
            pointer_condition = "attribute_not_exists(#pk) OR last_version = :prev"
        else:
            pointer_condition = "attribute_exists(#pk) AND last_version = :prev"
        items: list[TransactWriteItemTypeDef] = [
            {
                "ConditionCheck": {
                    "TableName": self._table,
                    "Key": {PK: _s(tenant_pk(agent.tenant_id)), SK: _s(agent_sk(agent.id))},
                    "ConditionExpression": "attribute_exists(#pk) AND #rev = :rev",
                    "ExpressionAttributeNames": {"#pk": PK, "#rev": "revision"},
                    "ExpressionAttributeValues": {":rev": _n(expected_revision)},
                }
            },
            {
                "Update": {
                    "TableName": self._table,
                    "Key": pointer_key,
                    "UpdateExpression": (
                        "SET last_version = :n, generation = if_not_exists(generation, :zero), "
                        "entity = :entity"
                    ),
                    "ConditionExpression": pointer_condition,
                    "ExpressionAttributeNames": {"#pk": PK},
                    "ExpressionAttributeValues": {
                        ":n": _n(number),
                        ":prev": _n(pointer.last_version),
                        ":zero": _n(0),
                        ":entity": _s("agent_pointer"),
                    },
                }
            },
            {
                "Put": {
                    "TableName": self._table,
                    "Item": {
                        **self._key(agent.tenant_id, agent.id, version_sk(number)),
                        "entity": _s("agent_version"),
                        **_model_attrs(version),
                    },
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            },
            self._audit(
                agent.tenant_id,
                AuditAction.VERSION_CREATED,
                actor,
                agent.id,
                {"version": number, "draft_revision": expected_revision},
                now,
            ),
        ]
        if tools and pin is not None:
            items += pin(number)
        self._transact(items)
        return version

    def archive_version(self, tenant_id: str, agent_id: str, number: int) -> None:
        """A dependency the version pinned is gone: it can only be copied into a draft
        from now on (ADR-0005). A version that no longer exists is left alone."""
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, agent_id, version_sk(number)),
                UpdateExpression="SET #status = :archived",
                ConditionExpression="attribute_exists(#pk)",
                ExpressionAttributeNames={"#status": "status", "#pk": PK},
                ExpressionAttributeValues={":archived": _s(VersionStatus.ARCHIVED.value)},
            )
        except ClientError as exc:
            if not _canceled(exc):
                raise

    def retained_versions(self, tenant_id: str, agent_id: str) -> frozenset[int]:
        """Versions of the live, previous and candidate deployments: what AWS must keep
        serving or building (ADR-0005 retention)."""
        pointer = self.pointer(tenant_id, agent_id)
        numbers: set[int] = set()
        for deployment_id in (pointer.live, pointer.previous, pointer.candidate):
            if deployment_id is not None:
                try:
                    numbers.add(self.deployment(tenant_id, agent_id, deployment_id).version)
                except DeploymentNotFoundError:
                    continue
        return frozenset(numbers)

    def retained_deployments(self, tenant_id: str, agent_id: str) -> frozenset[str]:
        """The live, previous and candidate deployments: their harnesses are kept."""
        pointer = self.pointer(tenant_id, agent_id)
        ids = (pointer.live, pointer.previous, pointer.candidate)
        return frozenset(i for i in ids if i is not None)

    # ------------------------------------------------------------------ deployments

    def start_deployment(
        self, tenant_id: str, agent_id: str, version_number: int, *, actor: str
    ) -> Deployment:
        version = self.version(tenant_id, agent_id, version_number)
        if version.status is VersionStatus.ARCHIVED:
            raise VersionArchivedError()
        pointer = self.pointer(tenant_id, agent_id)
        replaced = pointer.candidate
        if replaced is not None and not self._held(tenant_id, agent_id, replaced):
            raise DeploymentInProgressError()
        now = self._clock()
        deployment = Deployment(
            id=new_deployment_id(),
            tenant_id=tenant_id,
            agent_id=agent_id,
            version=version_number,
            state=DeploymentState.BUILDING,
            publisher=actor,
            created_at=now,
        )
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            **self._key(tenant_id, agent_id, deployment_sk(deployment.id)),
                            "entity": _s("deployment"),
                            **_model_attrs(deployment),
                        },
                        "ConditionExpression": "attribute_not_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, agent_id, version_sk(version_number)),
                        "ConditionExpression": "#status = :active",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":active": _s(VersionStatus.ACTIVE.value)},
                    }
                },
                # The generation check covers replacing a candidate that failed its cases.
                self._pointer_update(
                    tenant_id,
                    agent_id,
                    pointer,
                    {"candidate": deployment.id},
                    condition_free=replaced is None,
                ),
                self._job_put(
                    Job(
                        id=build_job_id(deployment.id),
                        kind=JobKind.BUILD,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        deployment_id=deployment.id,
                    )
                ),
                self._audit(
                    tenant_id,
                    AuditAction.DEPLOYMENT_STARTED,
                    actor,
                    deployment.id,
                    {"agent_id": agent_id, "version": version_number},
                    now,
                ),
            ]
        )
        return deployment

    def mark_built(
        self,
        tenant_id: str,
        agent_id: str,
        deployment_id: str,
        manifest: Manifest,
        *,
        evaluate: bool = False,
    ) -> Deployment:
        """building -> awaiting_approval, or -> evaluating with its job if the version has
        test cases. Records what was built; the build job ends."""
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        now = self._clock()
        state = DeploymentState.EVALUATING if evaluate else DeploymentState.AWAITING_APPROVAL
        items: list[TransactWriteItemTypeDef] = [
            self._state_change(
                deployment,
                DeploymentState.BUILDING,
                state,
                {"built_at": now.isoformat()},
                manifest=manifest,
            ),
            self._job_delete(build_job_id(deployment_id)),
        ]
        if evaluate:
            items.append(
                self._job_put(
                    Job(
                        id=evaluate_job_id(deployment_id),
                        kind=JobKind.EVALUATE,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        deployment_id=deployment_id,
                    )
                )
            )
        self._transact(items)
        return deployment.model_copy(update={"state": state, "built_at": now, "manifest": manifest})

    # ------------------------------------------------------------------ test cases

    def cases(self, tenant_id: str, agent_id: str) -> list[EvalCase]:
        item = self._get(self._key(tenant_id, agent_id, CASES_SK))
        if item is None:
            return []
        stored = _plain(_deserializer.deserialize(item["cases"]))
        return [EvalCase.model_validate(c) for c in stored]

    def put_cases(
        self, tenant_id: str, agent_id: str, cases: Sequence[EvalCase], *, actor: str
    ) -> None:
        """Replace the agent's test cases, audited: removing one weakens the gate."""
        now = self._clock()
        self._transact(
            [
                {
                    "ConditionCheck": {
                        "TableName": self._table,
                        "Key": {PK: _s(tenant_pk(tenant_id)), SK: _s(agent_sk(agent_id))},
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                    }
                },
                {
                    "Put": {
                        "TableName": self._table,
                        "Item": {
                            **self._key(tenant_id, agent_id, CASES_SK),
                            "entity": _s("test_cases"),
                            "cases": _to_attr([c.model_dump(mode="json") for c in cases]),
                        },
                    }
                },
                self._audit(
                    tenant_id,
                    AuditAction.TEST_CASES_CHANGED,
                    actor,
                    agent_id,
                    {"cases": len(cases)},
                    now,
                ),
            ]
        )

    # ------------------------------------------------------------------ evaluations

    def evaluation(self, tenant_id: str, agent_id: str, deployment_id: str) -> Evaluation | None:
        item = self._get(self._key(tenant_id, agent_id, evaluation_sk(deployment_id)))
        return _model(Evaluation, item) if item else None

    def finish_evaluation(
        self, tenant_id: str, agent_id: str, evaluation: Evaluation, *, score: bool
    ) -> None:
        """evaluating -> awaiting_approval or evaluation_failed, with the results. `score`
        adds the job that fills in quality scores."""
        deployment = self.deployment(tenant_id, agent_id, evaluation.deployment_id)
        items: list[TransactWriteItemTypeDef] = [
            self._state_change(
                deployment,
                DeploymentState.EVALUATING,
                DeploymentState.AWAITING_APPROVAL
                if evaluation.passed
                else DeploymentState.EVALUATION_FAILED,
            ),
            {
                "Put": {
                    "TableName": self._table,
                    "Item": {
                        **self._key(tenant_id, agent_id, evaluation_sk(deployment.id)),
                        "entity": _s("evaluation"),
                        **_model_attrs(evaluation),
                    },
                }
            },
            self._job_delete(evaluate_job_id(deployment.id)),
            self._audit(
                tenant_id,
                AuditAction.DEPLOYMENT_EVALUATED,
                deployment.publisher,
                deployment.id,
                {
                    "agent_id": agent_id,
                    "version": deployment.version,
                    "passed": evaluation.passed,
                    "cases": len(evaluation.cases),
                    "failed_cases": sum(not c.passed for c in evaluation.cases),
                },
                evaluation.finished_at,
            ),
        ]
        if score:
            items.append(
                self._job_put(
                    Job(
                        id=score_job_id(deployment.id),
                        kind=JobKind.SCORE,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        deployment_id=deployment.id,
                    )
                )
            )
        self._transact(items)

    def set_scores(
        self, tenant_id: str, agent_id: str, deployment_id: str, cases: Sequence[CaseResult]
    ) -> None:
        """Only the case results, so that an override made meanwhile is kept. Nothing is
        written if the evaluation was deleted."""
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, agent_id, evaluation_sk(deployment_id)),
                UpdateExpression="SET #cases = :cases",
                ConditionExpression="attribute_exists(#pk)",
                ExpressionAttributeNames={"#cases": "cases", "#pk": PK},
                ExpressionAttributeValues={
                    ":cases": _to_attr([c.model_dump(mode="json") for c in cases])
                },
            )
        except ClientError as exc:
            if not _canceled(exc):
                raise

    def override(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str, reason: str
    ) -> None:
        """evaluation_failed -> awaiting_approval, with the owner's reason audited."""
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        pointer = self.pointer(tenant_id, agent_id)
        if (
            deployment.state is not DeploymentState.EVALUATION_FAILED
            or pointer.candidate != deployment_id
        ):
            raise NotEvaluationFailedError()
        now = self._clock()
        self._transact(
            [
                self._state_change(
                    deployment,
                    DeploymentState.EVALUATION_FAILED,
                    DeploymentState.AWAITING_APPROVAL,
                ),
                self._pointer_update(tenant_id, agent_id, pointer, {}),
                {
                    "Update": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, agent_id, evaluation_sk(deployment_id)),
                        "UpdateExpression": (
                            "SET overridden_by = :by, override_reason = :why, overridden_at = :at"
                        ),
                        "ConditionExpression": "attribute_exists(#pk)",
                        "ExpressionAttributeNames": {"#pk": PK},
                        "ExpressionAttributeValues": {
                            ":by": _s(actor),
                            ":why": _s(reason),
                            ":at": _s(now.isoformat()),
                        },
                    }
                },
                self._audit(
                    tenant_id,
                    AuditAction.DEPLOYMENT_OVERRIDDEN,
                    actor,
                    deployment_id,
                    {"agent_id": agent_id, "version": deployment.version, "reason": reason},
                    now,
                ),
            ]
        )

    # ------------------------------------------------------------------ run counts

    def count_run(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, failed: bool, cost: int
    ) -> None:
        """Totals of a deployment's invocations, for its report."""
        self._client.update_item(
            TableName=self._table,
            Key=self._key(tenant_id, agent_id, stats_sk(deployment_id)),
            UpdateExpression="SET #e = :entity ADD #r :one, #f :f, #c :c",
            ExpressionAttributeNames={
                "#e": "entity",
                "#r": "runs",
                "#f": "failed",
                "#c": "cost_micro_usd",
            },
            ExpressionAttributeValues={
                ":entity": _s("deployment_stats"),
                ":one": _n(1),
                ":f": _n(int(failed)),
                ":c": _n(cost),
            },
        )

    def run_totals(self, tenant_id: str, agent_id: str, deployment_id: str) -> tuple[int, int, int]:
        """(runs, failed, cost in micro-USD)."""
        item = self._get(self._key(tenant_id, agent_id, stats_sk(deployment_id))) or {}
        runs, failed, cost = (
            int(item.get(name, {}).get("N", "0")) for name in ("runs", "failed", "cost_micro_usd")
        )
        return runs, failed, cost

    def mark_build_failed(
        self, tenant_id: str, agent_id: str, deployment: Deployment, reason: str
    ) -> None:
        """A build or a promotion failed: the deployment ends and frees the candidate.
        `live` and `previous` are not touched."""
        current = self.deployment(tenant_id, agent_id, deployment.id)
        if current.state not in (DeploymentState.BUILDING, DeploymentState.PROMOTING):
            raise LifecycleChangedError()
        job = (
            build_job_id(deployment.id)
            if current.state is DeploymentState.BUILDING
            else promote_job_id(deployment.id)
        )
        pointer = self.pointer(tenant_id, agent_id)
        now = self._clock()
        self._transact(
            [
                self._state_change(
                    current,
                    current.state,
                    DeploymentState.BUILD_FAILED,
                    {"decided_at": now.isoformat(), "reason": reason[:500]},
                ),
                self._pointer_update(tenant_id, agent_id, pointer, {"candidate": None}),
                self._job_delete(job),
                self._audit(
                    tenant_id,
                    AuditAction.DEPLOYMENT_BUILD_FAILED,
                    current.publisher,
                    current.id,
                    {"agent_id": agent_id, "version": current.version, "step": current.state.value},
                    now,
                ),
            ]
        )

    def approve(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, approver: str
    ) -> Deployment:
        """awaiting_approval -> promoting, with a promote job (ADR-0009).

        `live` and `previous` keep their places until the promotion finishes. A
        self-approval (approver = publisher) also requires, in the same transaction,
        that the workspace does not require approval.
        """
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        pointer = self.pointer(tenant_id, agent_id)
        if (
            deployment.state is not DeploymentState.AWAITING_APPROVAL
            or pointer.candidate != deployment_id
        ):
            raise NotAwaitingApprovalError()
        now = self._clock()
        self_approved = approver == deployment.publisher
        items: list[TransactWriteItemTypeDef] = [
            self._state_change(
                deployment,
                DeploymentState.AWAITING_APPROVAL,
                DeploymentState.PROMOTING,
                {
                    "approver": approver,
                    "self_approved": self_approved,
                    "decided_at": now.isoformat(),
                },
            ),
            # No slot changes: this only checks that the pointer is still the one read.
            self._pointer_update(tenant_id, agent_id, pointer, {}),
            self._job_put(
                Job(
                    id=promote_job_id(deployment_id),
                    kind=JobKind.PROMOTE,
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    deployment_id=deployment_id,
                )
            ),
            self._audit(
                tenant_id,
                AuditAction.DEPLOYMENT_APPROVED,
                approver,
                deployment_id,
                {
                    "agent_id": agent_id,
                    "version": deployment.version,
                    "self_approved": self_approved,
                    "replaced": pointer.live,
                },
                now,
            ),
        ]
        if self_approved:
            items.append(
                {
                    "ConditionCheck": {
                        "TableName": self._table,
                        "Key": {PK: _s(tenant_pk(tenant_id)), SK: _s(WORKSPACE_SK)},
                        "ConditionExpression": (
                            "attribute_not_exists(require_approval) OR require_approval = :false"
                        ),
                        "ExpressionAttributeValues": {":false": {"BOOL": False}},
                    }
                }
            )
        self._transact(items)
        return deployment.model_copy(
            update={
                "state": DeploymentState.PROMOTING,
                "approver": approver,
                "self_approved": self_approved,
                "decided_at": now,
            }
        )

    def finish_promotion(
        self, tenant_id: str, agent_id: str, deployment_id: str, manifest: Manifest
    ) -> Deployment:
        """promoting -> live: the pointer flips, the old live becomes previous."""
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        pointer = self.pointer(tenant_id, agent_id)
        if deployment.state is not DeploymentState.PROMOTING or pointer.candidate != deployment_id:
            raise LifecycleChangedError()
        now = self._clock()
        items: list[TransactWriteItemTypeDef] = [
            self._state_change(
                deployment,
                DeploymentState.PROMOTING,
                DeploymentState.LIVE,
                {"live_at": now.isoformat()},
                manifest=manifest,
            ),
            self._pointer_update(
                tenant_id,
                agent_id,
                pointer,
                {"live": deployment_id, "previous": pointer.live, "candidate": None},
            ),
            self._job_delete(promote_job_id(deployment_id)),
        ]
        if pointer.live is not None:
            items.append(
                self._state_change_by_id(
                    tenant_id,
                    agent_id,
                    pointer.live,
                    DeploymentState.LIVE,
                    DeploymentState.PREVIOUS,
                )
            )
        if pointer.previous is not None:
            items.append(
                self._state_change_by_id(
                    tenant_id,
                    agent_id,
                    pointer.previous,
                    DeploymentState.PREVIOUS,
                    DeploymentState.RETIRED,
                )
            )
        self._transact(items)
        return deployment.model_copy(
            update={"state": DeploymentState.LIVE, "live_at": now, "manifest": manifest}
        )

    # ------------------------------------------------------------------ harness and jobs

    def harness(self, tenant_id: str, agent_id: str) -> HarnessRecord | None:
        item = self._get(self._key(tenant_id, agent_id, HARNESS_SK))
        return _model(HarnessRecord, item) if item else None

    def put_harness(self, tenant_id: str, agent_id: str, record: HarnessRecord) -> None:
        self._client.put_item(
            TableName=self._table,
            Item={
                **self._key(tenant_id, agent_id, HARNESS_SK),
                "entity": _s("agent_harness"),
                **_model_attrs(record),
            },
        )

    def job(self, job_id: str) -> Job | None:
        item = self._get({PK: _s(self._jobs), SK: _s(job_sk(job_id))})
        return _model(Job, _without_lease(item)) if item else None

    def pending_jobs(self) -> list[Job]:
        return [_model(Job, _without_lease(i)) for i in self._query_all(self._jobs, JOB_SK_PREFIX)]

    def agents_with_pointers(self) -> list[tuple[str, str]]:
        """Every agent, in every workspace, that was ever deployed. The one read that
        crosses workspaces: the daily check's, which no request can reach."""
        params: dict[str, Any] = {
            "TableName": self._table,
            "FilterExpression": "#sk = :sk",
            "ProjectionExpression": "#pk",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {":sk": _s(POINTER_SK)},
        }
        found: list[tuple[str, str]] = []
        while True:
            resp = self._client.scan(**params)
            for item in resp.get("Items", []):
                _, tenant_id, _, agent_id = item[PK]["S"].split("#")
                found.append((tenant_id, agent_id))
            if "LastEvaluatedKey" not in resp:
                return sorted(found)
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def overdue_jobs(self) -> list[Job]:
        """Unfinished jobs no worker holds and whose retry wait is over: the wait after a
        job's lease ends doubles with each attempt, up to a day."""
        now = self._clock().timestamp()
        found: list[Job] = []
        for item in self._query_all(self._jobs, JOB_SK_PREFIX):
            job = _model(Job, _without_lease(item))
            until = item.get("lease_until")
            if until is None or now >= int(until["N"]) + _retry_wait_seconds(job.attempts):
                found.append(job)
        return found

    def claim_job(self, job_id: str, *, owner: str, until: datetime, start: bool = False) -> bool:
        """Take or renew the lease on a job. False if another worker holds it, or it is
        finished. `start` counts an attempt."""
        values = {
            ":owner": _s(owner),
            ":until": _n(int(until.timestamp())),
            ":now": _n(int(self._clock().timestamp())),
        }
        update = "SET lease_owner = :owner, lease_until = :until"
        if start:
            update += " ADD attempts :one"
            values[":one"] = _n(1)
        try:
            self._client.update_item(
                TableName=self._table,
                Key={PK: _s(self._jobs), SK: _s(job_sk(job_id))},
                UpdateExpression=update,
                ConditionExpression=(
                    "attribute_exists(#pk) AND (attribute_not_exists(lease_until) "
                    "OR lease_until < :now OR lease_owner = :owner)"
                ),
                ExpressionAttributeNames={"#pk": PK},
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if _canceled(exc):
                return False
            raise
        return True

    def finish_job(self, job_id: str) -> None:
        """For jobs no state change ends (cleanup), or that found nothing left to do."""
        self._client.delete_item(
            TableName=self._table, Key={PK: _s(self._jobs), SK: _s(job_sk(job_id))}
        )

    def _job_put(self, job: Job) -> "TransactWriteItemTypeDef":
        return {
            "Put": {
                "TableName": self._table,
                "Item": {
                    PK: _s(self._jobs),
                    SK: _s(job_sk(job.id)),
                    "entity": _s("job"),
                    **_model_attrs(job),
                },
                "ConditionExpression": "attribute_not_exists(#pk)",
                "ExpressionAttributeNames": {"#pk": PK},
            }
        }

    def member_cleanup(
        self, tenant_id: str, user_sub: str
    ) -> "tuple[Job, TransactWriteItemTypeDef]":
        """The job for a member being removed, and its item for the same transaction."""
        job = Job(
            id=f"forget-{secrets.token_hex(16)}",
            kind=JobKind.FORGET_MEMBER,
            tenant_id=tenant_id,
            agent_id="",
            member=user_sub,
        )
        return job, self._job_put(job)

    def _job_delete(self, job_id: str) -> "TransactWriteItemTypeDef":
        return {
            "Delete": {
                "TableName": self._table,
                "Key": {PK: _s(self._jobs), SK: _s(job_sk(job_id))},
            }
        }

    def reject(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str, reason: str | None
    ) -> Deployment:
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        pointer = self.pointer(tenant_id, agent_id)
        rejectable = (DeploymentState.AWAITING_APPROVAL, DeploymentState.EVALUATION_FAILED)
        if deployment.state not in rejectable or pointer.candidate != deployment_id:
            raise NotAwaitingApprovalError()
        now = self._clock()
        changes: dict[str, str | bool | None] = {"approver": actor, "decided_at": now.isoformat()}
        if reason:
            changes["reason"] = reason
        self._transact(
            [
                self._state_change(deployment, deployment.state, DeploymentState.REJECTED, changes),
                self._pointer_update(tenant_id, agent_id, pointer, {"candidate": None}),
                self._audit(
                    tenant_id,
                    AuditAction.DEPLOYMENT_REJECTED,
                    actor,
                    deployment_id,
                    {"agent_id": agent_id, "version": deployment.version, "reason": reason},
                    now,
                ),
            ]
        )
        return deployment.model_copy(
            update={
                "state": DeploymentState.REJECTED,
                "approver": actor,
                "decided_at": now,
                "reason": reason,
            }
        )

    def rollback(self, tenant_id: str, agent_id: str, *, actor: str) -> Pointer:
        """Swap `live` and `previous` (ADR-0002: a pointer flip, no build)."""
        pointer = self.pointer(tenant_id, agent_id)
        if pointer.live is None or pointer.previous is None:
            raise NoPreviousDeploymentError()
        now = self._clock()
        self._transact(
            [
                self._state_change_by_id(
                    tenant_id,
                    agent_id,
                    pointer.live,
                    DeploymentState.LIVE,
                    DeploymentState.PREVIOUS,
                ),
                self._state_change_by_id(
                    tenant_id,
                    agent_id,
                    pointer.previous,
                    DeploymentState.PREVIOUS,
                    DeploymentState.LIVE,
                ),
                self._pointer_update(
                    tenant_id,
                    agent_id,
                    pointer,
                    {"live": pointer.previous, "previous": pointer.live},
                ),
                self._audit(
                    tenant_id,
                    AuditAction.ROLLED_BACK,
                    actor,
                    agent_id,
                    {"from": pointer.live, "to": pointer.previous},
                    now,
                ),
            ]
        )
        return pointer.model_copy(
            update={
                "live": pointer.previous,
                "previous": pointer.live,
                "generation": pointer.generation + 1,
            }
        )

    # ------------------------------------------------------------------ agent deletion

    def delete_agent(
        self, tenant_id: str, agent_id: str, *, actor: str, published: bool
    ) -> Job | None:
        """Delete the draft and everything published from it, audited. The pointer must
        be unchanged since the caller checked who may delete (owners only if live)."""
        pointer = self.pointer(tenant_id, agent_id)
        candidate = pointer.candidate
        if candidate is not None and not self._held(tenant_id, agent_id, candidate):
            raise DeploymentInProgressError()
        if (pointer.live is not None) != published:
            raise LifecycleChangedError()
        now = self._clock()
        items: list[TransactWriteItemTypeDef] = [
            {
                "Delete": {
                    "TableName": self._table,
                    "Key": {PK: _s(tenant_pk(tenant_id)), SK: _s(agent_sk(agent_id))},
                    "ConditionExpression": "attribute_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            },
            self._audit(
                tenant_id,
                AuditAction.AGENT_DELETED,
                actor,
                agent_id,
                {"was_live": pointer.live is not None, "versions": pointer.last_version},
                now,
            ),
        ]
        harness = self.harness(tenant_id, agent_id)
        cleanup: Job | None = None
        if harness is not None:
            cleanup = Job(
                id=f"cleanup-{agent_id}",
                kind=JobKind.CLEANUP,
                tenant_id=tenant_id,
                agent_id=agent_id,
                harness=harness,
            )
            items.append(self._job_put(cleanup))
        if pointer.generation or pointer.last_version:
            items.append(
                {
                    "Delete": {
                        "TableName": self._table,
                        "Key": self._key(tenant_id, agent_id, POINTER_SK),
                        "ConditionExpression": "generation = :g AND last_version = :v",
                        "ExpressionAttributeValues": {
                            ":g": _n(pointer.generation),
                            ":v": _n(pointer.last_version),
                        },
                    }
                }
            )
        self._transact(items)
        # The pointer is gone, so nothing can publish any more. Remove the history too;
        # if this is interrupted, the leftovers are unreachable (their agent ID is gone).
        keys = [
            {PK: i[PK], SK: i[SK]}
            for prefix in (
                VERSION_SK_PREFIX,
                DEPLOYMENT_SK_PREFIX,
                EVALUATION_SK_PREFIX,
                STATS_SK_PREFIX,
                CASES_SK,
            )
            for i in self._query_all(agent_life_pk(tenant_id, agent_id), prefix)
        ]
        if harness is not None:
            keys.append(self._key(tenant_id, agent_id, HARNESS_SK))
        for start in range(0, len(keys), 25):
            batch = [{"DeleteRequest": {"Key": k}} for k in keys[start : start + 25]]
            request: dict[str, Any] = {self._table: batch}
            while request:
                resp = self._client.batch_write_item(RequestItems=request)
                request = dict(resp.get("UnprocessedItems") or {})
        return cleanup

    # ------------------------------------------------------------------ building blocks

    def _held(self, tenant_id: str, agent_id: str, deployment_id: str) -> bool:
        """A candidate that failed its cases: it does not stand in the way."""
        state = self.deployment(tenant_id, agent_id, deployment_id).state
        return state is DeploymentState.EVALUATION_FAILED

    def _pointer_update(
        self,
        tenant_id: str,
        agent_id: str,
        pointer: Pointer,
        changes: dict[str, str | None],
        *,
        condition_free: bool = False,
    ) -> "TransactWriteItemTypeDef":
        """Set or remove pointer slots, bumping the generation the caller read.
        `condition_free` is for starting a deployment, which also requires the
        candidate slot to be empty."""
        sets = ["generation = :next"]
        removes: list[str] = []
        values: dict[str, AttributeValueTypeDef] = {
            ":next": _n(pointer.generation + 1),
            ":g": _n(pointer.generation),
        }
        for slot, value in changes.items():
            if value is None:
                removes.append(slot)
            else:
                sets.append(f"{slot} = :{slot}")
                values[f":{slot}"] = _s(value)
        expression = "SET " + ", ".join(sets)
        if removes:
            expression += " REMOVE " + ", ".join(removes)
        condition = "attribute_exists(#pk) AND generation = :g"
        if condition_free:
            condition += " AND attribute_not_exists(candidate)"
        return {
            "Update": {
                "TableName": self._table,
                "Key": self._key(tenant_id, agent_id, POINTER_SK),
                "UpdateExpression": expression,
                "ConditionExpression": condition,
                "ExpressionAttributeNames": {"#pk": PK},
                "ExpressionAttributeValues": values,
            }
        }

    def _state_change(
        self,
        deployment: Deployment,
        current: DeploymentState,
        new: DeploymentState,
        changes: dict[str, str | bool | None] | None = None,
        *,
        manifest: Manifest | None = None,
    ) -> "TransactWriteItemTypeDef":
        return self._state_change_by_id(
            deployment.tenant_id,
            deployment.agent_id,
            deployment.id,
            current,
            new,
            changes,
            manifest=manifest,
        )

    def _state_change_by_id(
        self,
        tenant_id: str,
        agent_id: str,
        deployment_id: str,
        current: DeploymentState,
        new: DeploymentState,
        changes: dict[str, str | bool | None] | None = None,
        *,
        manifest: Manifest | None = None,
    ) -> "TransactWriteItemTypeDef":
        sets = ["#state = :new"]
        values: dict[str, AttributeValueTypeDef] = {
            ":new": _s(new.value),
            ":cur": _s(current.value),
        }
        for name, value in (changes or {}).items():
            if value is None:
                continue
            sets.append(f"{name} = :{name}")
            values[f":{name}"] = {"BOOL": value} if isinstance(value, bool) else _s(value)
        if manifest is not None:
            sets.append("manifest = :manifest")
            values[":manifest"] = _to_attr(manifest.model_dump(mode="json"))
        return {
            "Update": {
                "TableName": self._table,
                "Key": self._key(tenant_id, agent_id, deployment_sk(deployment_id)),
                "UpdateExpression": "SET " + ", ".join(sets),
                "ConditionExpression": "#state = :cur",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": values,
            }
        }

    def _audit(
        self,
        tenant_id: str,
        action: AuditAction,
        actor: str,
        target: str,
        details: dict[str, DetailValue],
        at: datetime,
    ) -> "TransactWriteItemTypeDef":
        return audit_put(
            self._table,
            AuditEvent(
                workspace_id=tenant_id,
                action=action,
                actor=actor,
                target=target,
                at=at,
                details=details,
            ),
        )

    def _transact(self, items: list["TransactWriteItemTypeDef"]) -> None:
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if _canceled(exc):
                raise LifecycleChangedError() from None
            raise
