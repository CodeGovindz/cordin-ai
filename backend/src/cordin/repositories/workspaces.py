"""Workspaces, memberships and invites in the single table (Task 5d).

Each membership is stored twice: under the workspace (to list members and to check a
caller's role) and under the user (to list a user's workspaces without a scan or index).
Every change that touches more than one item is one DynamoDB transaction, and the
workspace item counts members and owners, so two rules hold even under concurrent
requests:

- a workspace always keeps at least one owner, and at least two while it requires
  approval for publishing (ADR-0005: the approver must be another owner);
- a workspace has at most MAX_MEMBERS members.

Every change also writes its audit entry in the same transaction (ADR-0005).
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError

from cordin.core.errors import ConflictError, NotFoundError
from cordin.domain.audit import AuditAction, AuditEvent
from cordin.domain.workspaces import (
    MAX_MEMBERS,
    MAX_WORKSPACES_PER_USER,
    Invite,
    Membership,
    Role,
    Workspace,
    new_invite_id,
    new_workspace_id,
    normalize_email,
)
from cordin.repositories.audit import audit_put
from cordin.repositories.table import (
    INVITE_SK_PREFIX,
    MEMBER_SK_PREFIX,
    PK,
    PROFILE_SK,
    SK,
    TTL_ATTRIBUTE,
    WORKSPACE_SK,
    invite_sk,
    invitee_pk,
    member_sk,
    tenant_pk,
    user_pk,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef, TransactWriteItemTypeDef

INVITE_TTL: Final = timedelta(days=7)
_MAX_PENDING_INVITES: Final = 50


class WorkspaceNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Workspace not found.")


class MemberNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Member not found.")


class InviteNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Invite not found.")


class LastOwnerError(ConflictError):
    code = "last_owner"

    def __init__(self) -> None:
        super().__init__("A workspace needs at least one owner. Make someone else owner first.")


class ApprovalNeedsTwoOwnersError(ConflictError):
    code = "approval_needs_two_owners"

    def __init__(self) -> None:
        super().__init__(
            "While publishing needs approval, the workspace must keep two owners, so that "
            "someone other than the publisher can approve. Add an owner or turn approval off."
        )


class AlreadyMemberError(ConflictError):
    code = "already_member"

    def __init__(self) -> None:
        super().__init__("You are already a member of this workspace.")


class WorkspaceFullError(ConflictError):
    code = "workspace_full"

    def __init__(self) -> None:
        super().__init__(f"A workspace can have at most {MAX_MEMBERS} members.")


class LimitReachedError(ConflictError):
    code = "limit_reached"


class ConcurrentChangeError(ConflictError):
    def __init__(self) -> None:
        super().__init__("This changed while you were editing it. Reload and try again.")


def email_hash(email: str) -> str:
    return hashlib.sha256(normalize_email(email).encode()).hexdigest()


def _s(value: str) -> "AttributeValueTypeDef":
    return {"S": value}


def _n(value: int) -> "AttributeValueTypeDef":
    return {"N": str(value)}


def _now() -> datetime:
    return datetime.now(UTC)


class WorkspaceRepository:
    def __init__(
        self,
        client: "DynamoDBClient",
        table_name: str,
        *,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._client = client
        self._table = table_name
        self._clock = clock

    # ------------------------------------------------------------------ reads

    def get(self, workspace_id: str) -> Workspace | None:
        item = self._get(tenant_pk(workspace_id), WORKSPACE_SK)
        if item is None:
            return None
        return Workspace(
            id=workspace_id,
            name=item["name"]["S"],
            created_by=item["created_by"]["S"],
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            member_count=int(item["member_count"]["N"]),
            owner_count=int(item["owner_count"]["N"]),
            require_approval=item.get("require_approval", {}).get("BOOL", False),
        )

    def membership(self, workspace_id: str, user_sub: str) -> Membership | None:
        item = self._get(tenant_pk(workspace_id), member_sk(user_sub))
        return self._membership(item) if item else None

    def for_user(self, user_sub: str) -> list[Membership]:
        return [self._membership(i) for i in self._query(user_pk(user_sub), MEMBER_SK_PREFIX)]

    def members(self, workspace_id: str) -> list[Membership]:
        return [self._membership(i) for i in self._query(tenant_pk(workspace_id), MEMBER_SK_PREFIX)]

    def default_workspace(self, user_sub: str) -> str | None:
        item = self._get(user_pk(user_sub), PROFILE_SK)
        return item["default_workspace_id"]["S"] if item else None

    # ------------------------------------------------------------------ workspaces

    def create(self, owner_sub: str, owner_email: str | None, name: str) -> Workspace:
        if len(self.for_user(owner_sub)) >= MAX_WORKSPACES_PER_USER:
            raise LimitReachedError(
                f"You can belong to at most {MAX_WORKSPACES_PER_USER} workspaces."
            )
        workspace = self._new_workspace(owner_sub, name)
        self._transact(self._create_items(workspace, owner_email))
        return workspace

    def ensure_default(self, user_sub: str, email: str | None, name: str) -> str:
        """The user's default workspace, created with them as owner on first sign-in."""
        existing = self.default_workspace(user_sub)
        if existing is not None:
            return existing
        workspace = self._new_workspace(user_sub, name)
        profile: TransactWriteItemTypeDef = {
            "Put": {
                "TableName": self._table,
                "Item": {
                    PK: _s(user_pk(user_sub)),
                    SK: _s(PROFILE_SK),
                    "entity": _s("user_profile"),
                    "default_workspace_id": _s(workspace.id),
                },
                "ConditionExpression": "attribute_not_exists(#pk)",
                "ExpressionAttributeNames": {"#pk": PK},
            }
        }
        try:
            self._transact([profile, *self._create_items(workspace, email)])
        except ConcurrentChangeError:
            # A concurrent first sign-in created it: use theirs.
            winner = self.default_workspace(user_sub)
            if winner is None:
                raise
            return winner
        return workspace.id

    def _new_workspace(self, owner_sub: str, name: str) -> Workspace:
        return Workspace(
            id=new_workspace_id(),
            name=name,
            created_by=owner_sub,
            created_at=self._clock(),
            member_count=1,
            owner_count=1,
        )

    def _create_items(
        self, workspace: Workspace, owner_email: str | None
    ) -> list["TransactWriteItemTypeDef"]:
        owner = Membership(
            workspace_id=workspace.id,
            workspace_name=workspace.name,
            user_sub=workspace.created_by,
            email=owner_email,
            role=Role.OWNER,
            joined_at=workspace.created_at,
        )
        return [
            {
                "Put": {
                    "TableName": self._table,
                    "Item": {
                        PK: _s(tenant_pk(workspace.id)),
                        SK: _s(WORKSPACE_SK),
                        "entity": _s("workspace"),
                        "name": _s(workspace.name),
                        "created_by": _s(workspace.created_by),
                        "created_at": _s(workspace.created_at.isoformat()),
                        "member_count": _n(1),
                        "owner_count": _n(1),
                    },
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            },
            *self._put_membership(owner),
        ]

    # ------------------------------------------------------------------ members

    def change_role(
        self, workspace_id: str, user_sub: str, role: Role, *, actor: str
    ) -> Membership:
        current = self.membership(workspace_id, user_sub)
        if current is None:
            raise MemberNotFoundError()
        if current.role is role:
            return current
        owner_delta = (role is Role.OWNER) - (current.role is Role.OWNER)
        items: list[TransactWriteItemTypeDef] = [
            {
                "Update": {
                    "TableName": self._table,
                    "Key": {PK: _s(pk), SK: _s(sk)},
                    "UpdateExpression": "SET #role = :new",
                    "ConditionExpression": "#role = :old",
                    "ExpressionAttributeNames": {"#role": "role"},
                    "ExpressionAttributeValues": {
                        ":new": _s(role.value),
                        ":old": _s(current.role.value),
                    },
                }
            }
            for pk, sk in (
                (tenant_pk(workspace_id), member_sk(user_sub)),
                (user_pk(user_sub), member_sk(workspace_id)),
            )
        ]
        items.append(self._count_update(workspace_id, members=0, owners=owner_delta))
        items.append(
            self._audit(
                workspace_id,
                AuditAction.MEMBER_ROLE_CHANGED,
                actor,
                user_sub,
                {"from": current.role.value, "to": role.value},
            )
        )
        self._transact_or_explain(items, workspace_id, user_sub, current, owner_delta)
        return replace(current, role=role)

    def remove(
        self,
        workspace_id: str,
        user_sub: str,
        *,
        actor: str,
        also: "Sequence[TransactWriteItemTypeDef]" = (),
    ) -> None:
        """`also` is written in the same transaction (the member's cleanup job)."""
        current = self.membership(workspace_id, user_sub)
        if current is None:
            raise MemberNotFoundError()
        owner_delta = -1 if current.role is Role.OWNER else 0
        items: list[TransactWriteItemTypeDef] = [
            {
                "Delete": {
                    "TableName": self._table,
                    "Key": {PK: _s(pk), SK: _s(sk)},
                    "ConditionExpression": "#role = :old",
                    "ExpressionAttributeNames": {"#role": "role"},
                    "ExpressionAttributeValues": {":old": _s(current.role.value)},
                }
            }
            for pk, sk in (
                (tenant_pk(workspace_id), member_sk(user_sub)),
                (user_pk(user_sub), member_sk(workspace_id)),
            )
        ]
        items.append(self._count_update(workspace_id, members=-1, owners=owner_delta))
        items.append(
            self._audit(
                workspace_id,
                AuditAction.MEMBER_REMOVED,
                actor,
                user_sub,
                {"role": current.role.value, "left": actor == user_sub},
            )
        )
        items += also
        self._transact_or_explain(items, workspace_id, user_sub, current, owner_delta)

    def _count_update(
        self, workspace_id: str, *, members: int, owners: int
    ) -> "TransactWriteItemTypeDef":
        conditions = ["attribute_exists(#pk)"]
        values: dict[str, AttributeValueTypeDef] = {":dm": _n(members), ":do": _n(owners)}
        if owners < 0:
            # Never remove the last owner, nor the second-last while approval is required.
            conditions.append(
                "owner_count > :one AND (attribute_not_exists(require_approval) "
                "OR require_approval = :false OR owner_count > :two)"
            )
            values[":one"] = _n(1)
            values[":two"] = _n(2)
            values[":false"] = {"BOOL": False}
        if members > 0:
            conditions.append("member_count < :max")
            values[":max"] = _n(MAX_MEMBERS)
        return {
            "Update": {
                "TableName": self._table,
                "Key": {PK: _s(tenant_pk(workspace_id)), SK: _s(WORKSPACE_SK)},
                "UpdateExpression": "ADD member_count :dm, owner_count :do",
                "ConditionExpression": " AND ".join(conditions),
                "ExpressionAttributeNames": {"#pk": PK},
                "ExpressionAttributeValues": values,
            }
        }

    def _transact_or_explain(
        self,
        items: list["TransactWriteItemTypeDef"],
        workspace_id: str,
        user_sub: str,
        current: Membership,
        owner_delta: int,
    ) -> None:
        try:
            self._transact(items)
        except ConcurrentChangeError:
            latest = self.membership(workspace_id, user_sub)
            if latest is not None and latest.role is current.role and owner_delta < 0:
                workspace = self.get(workspace_id)
                if workspace is not None and workspace.owner_count <= 1:
                    raise LastOwnerError() from None
                if workspace is not None and workspace.require_approval:
                    raise ApprovalNeedsTwoOwnersError() from None
            raise

    # ------------------------------------------------------------------ settings

    def set_require_approval(self, workspace_id: str, value: bool, *, actor: str) -> Workspace:
        """Turning approval on needs two owners, checked in the same write."""
        workspace = self.get(workspace_id)
        if workspace is None:
            raise WorkspaceNotFoundError()
        if workspace.require_approval is value:
            return workspace
        conditions = ["attribute_exists(#pk)"]
        values: dict[str, AttributeValueTypeDef] = {":v": {"BOOL": value}}
        if value:
            conditions.append("owner_count >= :two")
            values[":two"] = _n(2)
        update: TransactWriteItemTypeDef = {
            "Update": {
                "TableName": self._table,
                "Key": {PK: _s(tenant_pk(workspace_id)), SK: _s(WORKSPACE_SK)},
                "UpdateExpression": "SET require_approval = :v",
                "ConditionExpression": " AND ".join(conditions),
                "ExpressionAttributeNames": {"#pk": PK},
                "ExpressionAttributeValues": values,
            }
        }
        audit = self._audit(
            workspace_id,
            AuditAction.SETTINGS_CHANGED,
            actor,
            workspace_id,
            {"require_approval": value},
        )
        try:
            self._transact([update, audit])
        except ConcurrentChangeError:
            latest = self.get(workspace_id)
            if value and latest is not None and latest.owner_count < 2:
                raise ApprovalNeedsTwoOwnersError() from None
            raise
        return replace(workspace, require_approval=value)

    # ------------------------------------------------------------------ invites

    def create_invite(self, workspace_id: str, email: str, role: Role, invited_by: str) -> Invite:
        workspace = self.get(workspace_id)
        if workspace is None:
            raise WorkspaceNotFoundError()
        if len(self.invites(workspace_id)) >= _MAX_PENDING_INVITES:
            raise LimitReachedError(f"At most {_MAX_PENDING_INVITES} pending invites.")
        now = self._clock()
        invite = Invite(
            id=new_invite_id(),
            workspace_id=workspace_id,
            workspace_name=workspace.name,
            email=normalize_email(email),
            role=role,
            invited_by=invited_by,
            created_at=now,
            expires_at=now + INVITE_TTL,
        )
        attrs: dict[str, AttributeValueTypeDef] = {
            "entity": _s("invite"),
            "invite_id": _s(invite.id),
            "workspace_id": _s(workspace_id),
            "workspace_name": _s(workspace.name),
            "email": _s(invite.email),
            "role": _s(role.value),
            "invited_by": _s(invited_by),
            "created_at": _s(now.isoformat()),
            "expires_at": _s(invite.expires_at.isoformat()),
            TTL_ATTRIBUTE: _n(int(invite.expires_at.timestamp())),
        }
        puts: list[TransactWriteItemTypeDef] = [
            {"Put": {"TableName": self._table, "Item": {**key, **attrs}}}
            for key in self._invite_keys(invite)
        ]
        self._transact(
            [
                *puts,
                self._audit(
                    workspace_id,
                    AuditAction.INVITE_CREATED,
                    invited_by,
                    invite.id,
                    {"email": invite.email, "role": role.value},
                ),
            ]
        )
        return invite

    def invites(self, workspace_id: str) -> list[Invite]:
        now = self._clock()
        found = [self._invite(i) for i in self._query(tenant_pk(workspace_id), INVITE_SK_PREFIX)]
        return [i for i in found if i.expires_at > now]

    def invites_for(self, email: str) -> list[Invite]:
        now = self._clock()
        found = [
            self._invite(i) for i in self._query(invitee_pk(email_hash(email)), INVITE_SK_PREFIX)
        ]
        return [i for i in found if i.expires_at > now]

    def revoke_invite(self, workspace_id: str, invite_id: str, *, actor: str) -> None:
        invite = self._find_invite(workspace_id, invite_id)
        deletes: list[TransactWriteItemTypeDef] = [
            {
                "Delete": {
                    "TableName": self._table,
                    "Key": key,
                    "ConditionExpression": "attribute_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            }
            for key in self._invite_keys(invite)
        ]
        self._transact(
            [
                *deletes,
                self._audit(
                    workspace_id,
                    AuditAction.INVITE_REVOKED,
                    actor,
                    invite.id,
                    {"email": invite.email, "role": invite.role.value},
                ),
            ]
        )

    def accept_invite(
        self, workspace_id: str, invite_id: str, user_sub: str, verified_email: str
    ) -> Membership:
        """`verified_email` must be an address Cognito verified for this user."""
        invite = self._find_invite(workspace_id, invite_id)
        if invite.email != normalize_email(verified_email):
            raise InviteNotFoundError()  # do not reveal invites addressed to others
        if self.membership(workspace_id, user_sub) is not None:
            raise AlreadyMemberError()
        member = Membership(
            workspace_id=workspace_id,
            workspace_name=invite.workspace_name,
            user_sub=user_sub,
            email=invite.email,
            role=invite.role,
            joined_at=self._clock(),
        )
        consume: list[TransactWriteItemTypeDef] = [
            {
                "Delete": {
                    "TableName": self._table,
                    "Key": key,
                    "ConditionExpression": "attribute_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            }
            for key in self._invite_keys(invite)
        ]
        owners = 1 if invite.role is Role.OWNER else 0
        try:
            self._transact(
                [
                    *consume,
                    *self._put_membership(member),
                    self._count_update(workspace_id, members=1, owners=owners),
                    self._audit(
                        workspace_id,
                        AuditAction.INVITE_ACCEPTED,
                        user_sub,
                        invite.id,
                        {"role": invite.role.value},
                    ),
                ]
            )
        except ConcurrentChangeError:
            workspace = self.get(workspace_id)
            if workspace is not None and workspace.member_count >= MAX_MEMBERS:
                raise WorkspaceFullError() from None
            raise
        return member

    def _find_invite(self, workspace_id: str, invite_id: str) -> Invite:
        item = self._get(tenant_pk(workspace_id), invite_sk(invite_id))
        if item is None:
            raise InviteNotFoundError()
        invite = self._invite(item)
        if invite.expires_at <= self._clock():
            raise InviteNotFoundError()
        return invite

    @staticmethod
    def _invite_keys(invite: Invite) -> list[dict[str, "AttributeValueTypeDef"]]:
        return [
            {PK: _s(tenant_pk(invite.workspace_id)), SK: _s(invite_sk(invite.id))},
            {
                PK: _s(invitee_pk(email_hash(invite.email))),
                SK: _s(invite_sk(f"{invite.workspace_id}#{invite.id}")),
            },
        ]

    # ------------------------------------------------------------------ mapping

    def _put_membership(self, m: Membership) -> list["TransactWriteItemTypeDef"]:
        attrs: dict[str, AttributeValueTypeDef] = {
            "entity": _s("membership"),
            "workspace_id": _s(m.workspace_id),
            "workspace_name": _s(m.workspace_name),
            "user_sub": _s(m.user_sub),
            "role": _s(m.role.value),
            "joined_at": _s(m.joined_at.isoformat()),
        }
        if m.email is not None:
            attrs["email"] = _s(m.email)
        return [
            {
                "Put": {
                    "TableName": self._table,
                    "Item": {PK: _s(pk), SK: _s(sk), **attrs},
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": {"#pk": PK},
                }
            }
            for pk, sk in (
                (tenant_pk(m.workspace_id), member_sk(m.user_sub)),
                (user_pk(m.user_sub), member_sk(m.workspace_id)),
            )
        ]

    @staticmethod
    def _membership(item: dict[str, Any]) -> Membership:
        return Membership(
            workspace_id=item["workspace_id"]["S"],
            workspace_name=item["workspace_name"]["S"],
            user_sub=item["user_sub"]["S"],
            email=item["email"]["S"] if "email" in item else None,
            role=Role(item["role"]["S"]),
            joined_at=datetime.fromisoformat(item["joined_at"]["S"]),
        )

    @staticmethod
    def _invite(item: dict[str, Any]) -> Invite:
        return Invite(
            id=item["invite_id"]["S"],
            workspace_id=item["workspace_id"]["S"],
            workspace_name=item["workspace_name"]["S"],
            email=item["email"]["S"],
            role=Role(item["role"]["S"]),
            invited_by=item["invited_by"]["S"],
            created_at=datetime.fromisoformat(item["created_at"]["S"]),
            expires_at=datetime.fromisoformat(item["expires_at"]["S"]),
        )

    # ------------------------------------------------------------------ low level

    def _audit(
        self,
        workspace_id: str,
        action: AuditAction,
        actor: str,
        target: str,
        details: dict[str, str | int | bool | None],
    ) -> "TransactWriteItemTypeDef":
        return audit_put(
            self._table,
            AuditEvent(
                workspace_id=workspace_id,
                action=action,
                actor=actor,
                target=target,
                at=self._clock(),
                details=details,
            ),
        )

    def _get(self, pk: str, sk: str) -> dict[str, Any] | None:
        resp = self._client.get_item(
            TableName=self._table, Key={PK: _s(pk), SK: _s(sk)}, ConsistentRead=True
        )
        item = resp.get("Item")
        return dict(item) if item else None

    def _query(self, pk: str, sk_prefix: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
            "ExpressionAttributeNames": {"#pk": PK, "#sk": SK},
            "ExpressionAttributeValues": {":pk": _s(pk), ":prefix": _s(sk_prefix)},
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.query(**params)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _transact(self, items: list["TransactWriteItemTypeDef"]) -> None:
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in (
                "TransactionCanceledException",
                "ConditionalCheckFailedException",
            ):
                raise ConcurrentChangeError() from None
            raise
