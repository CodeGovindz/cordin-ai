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
from collections.abc import Callable, Iterator
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from pydantic import BaseModel

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.agents import Agent
from cordin.domain.audit import AuditAction, AuditEvent, DetailValue
from cordin.domain.lifecycle import (
    MAX_VERSION,
    AgentVersion,
    Deployment,
    DeploymentState,
    Manifest,
    Pointer,
    VersionStatus,
    new_deployment_id,
    spec_hash,
)
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    DEPLOYMENT_SK_PREFIX,
    PK,
    POINTER_SK,
    SK,
    VERSION_SK_PREFIX,
    WORKSPACE_SK,
    agent_life_pk,
    agent_sk,
    deployment_sk,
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
        self, client: "DynamoDBClient", table_name: str, *, clock: Callable[[], datetime]
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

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

    def create_version(self, agent: Agent, *, expected_revision: int, actor: str) -> AgentVersion:
        """Snapshot the draft. Fails if the draft is no longer at `expected_revision`."""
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
        self._transact(items)
        return version

    # ------------------------------------------------------------------ deployments

    def start_deployment(
        self, tenant_id: str, agent_id: str, version_number: int, *, actor: str
    ) -> Deployment:
        version = self.version(tenant_id, agent_id, version_number)
        if version.status is VersionStatus.ARCHIVED:
            raise VersionArchivedError()
        pointer = self.pointer(tenant_id, agent_id)
        if pointer.candidate is not None:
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
                self._pointer_update(
                    tenant_id, agent_id, pointer, {"candidate": deployment.id}, condition_free=True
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
        self, tenant_id: str, agent_id: str, deployment_id: str, manifest: Manifest
    ) -> Deployment:
        now = self._clock()
        try:
            resp = self._client.update_item(
                TableName=self._table,
                Key=self._key(tenant_id, agent_id, deployment_sk(deployment_id)),
                UpdateExpression="SET #state = :next, built_at = :now, manifest = :manifest",
                ConditionExpression="#state = :building",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={
                    ":next": _s(DeploymentState.AWAITING_APPROVAL.value),
                    ":building": _s(DeploymentState.BUILDING.value),
                    ":now": _s(now.isoformat()),
                    ":manifest": _to_attr(manifest.model_dump(mode="json")),
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if _canceled(exc):
                raise LifecycleChangedError() from None
            raise
        return _model(Deployment, dict(resp["Attributes"]))

    def mark_build_failed(
        self, tenant_id: str, agent_id: str, deployment: Deployment, reason: str
    ) -> None:
        pointer = self.pointer(tenant_id, agent_id)
        now = self._clock()
        self._transact(
            [
                self._state_change(
                    deployment,
                    DeploymentState.BUILDING,
                    DeploymentState.BUILD_FAILED,
                    {"decided_at": now.isoformat(), "reason": reason[:500]},
                ),
                self._pointer_update(tenant_id, agent_id, pointer, {"candidate": None}),
                self._audit(
                    tenant_id,
                    AuditAction.DEPLOYMENT_BUILD_FAILED,
                    deployment.publisher,
                    deployment.id,
                    {"agent_id": agent_id, "version": deployment.version},
                    now,
                ),
            ]
        )

    def approve(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, approver: str
    ) -> Deployment:
        """Make an awaiting deployment live. A self-approval (approver = publisher) also
        requires, in the same transaction, that the workspace does not require approval."""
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
                DeploymentState.LIVE,
                {
                    "approver": approver,
                    "self_approved": self_approved,
                    "decided_at": now.isoformat(),
                },
            ),
            self._pointer_update(
                tenant_id,
                agent_id,
                pointer,
                {"live": deployment_id, "previous": pointer.live, "candidate": None},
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
                "state": DeploymentState.LIVE,
                "approver": approver,
                "self_approved": self_approved,
                "decided_at": now,
            }
        )

    def reject(
        self, tenant_id: str, agent_id: str, deployment_id: str, *, actor: str, reason: str | None
    ) -> Deployment:
        deployment = self.deployment(tenant_id, agent_id, deployment_id)
        pointer = self.pointer(tenant_id, agent_id)
        if (
            deployment.state is not DeploymentState.AWAITING_APPROVAL
            or pointer.candidate != deployment_id
        ):
            raise NotAwaitingApprovalError()
        now = self._clock()
        changes: dict[str, str | bool | None] = {"approver": actor, "decided_at": now.isoformat()}
        if reason:
            changes["reason"] = reason
        self._transact(
            [
                self._state_change(
                    deployment, DeploymentState.AWAITING_APPROVAL, DeploymentState.REJECTED, changes
                ),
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

    def delete_agent(self, tenant_id: str, agent_id: str, *, actor: str, published: bool) -> None:
        """Delete the draft and everything published from it, audited. The pointer must
        be unchanged since the caller checked who may delete (owners only if live)."""
        pointer = self.pointer(tenant_id, agent_id)
        if pointer.candidate is not None:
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
            for prefix in (VERSION_SK_PREFIX, DEPLOYMENT_SK_PREFIX)
            for i in self._query_all(agent_life_pk(tenant_id, agent_id), prefix)
        ]
        for start in range(0, len(keys), 25):
            batch = [{"DeleteRequest": {"Key": k}} for k in keys[start : start + 25]]
            request: dict[str, Any] = {self._table: batch}
            while request:
                resp = self._client.batch_write_item(RequestItems=request)
                request = dict(resp.get("UnprocessedItems") or {})

    # ------------------------------------------------------------------ building blocks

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
    ) -> "TransactWriteItemTypeDef":
        return self._state_change_by_id(
            deployment.tenant_id, deployment.agent_id, deployment.id, current, new, changes
        )

    def _state_change_by_id(
        self,
        tenant_id: str,
        agent_id: str,
        deployment_id: str,
        current: DeploymentState,
        new: DeploymentState,
        changes: dict[str, str | bool | None] | None = None,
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
