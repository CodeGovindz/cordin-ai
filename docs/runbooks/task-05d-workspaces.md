# Task 5d runbook: workspaces, roles, invites, cross-tenant suite

A workspace is the tenant. Every agent and run belongs to one. People belong to
workspaces through memberships keyed by their Cognito `sub` (ADR-0003 decision 9).

## Which workspace a request uses

- `/v1/agents...` and `/v1/runs...`: the `X-Workspace-Id` header, or without it the
  user's default workspace (created, with the user as owner, at first sign-in; named
  "My workspace"; `GET /v1/me` → `default_workspace_id`).
- `/v1/workspaces/{workspace_id}/...`: the path.
- The caller's membership is read on every request (consistent read). A removal or role
  change applies to the next request. A workspace the caller is not in is `404`.

## Roles

| Permission | viewer | builder | owner |
|---|---|---|---|
| Read agents, runs, members | ✓ | ✓ | ✓ |
| Create, edit, delete agents; test chat | | ✓ | ✓ |
| Invite, revoke invites, change roles, remove members | | | ✓ |
| Leave the workspace | ✓ | ✓ | ✓ (not the last owner) |

Insufficient role: `403 forbidden`. Defined in `domain/workspaces.py` (`ROLE_PERMISSIONS`)
and enforced in `api/security.py`: each route declares its permission.

## Rules held by DynamoDB transactions

- At least one owner per workspace: demoting or removing an owner decrements
  `owner_count` with the condition `owner_count > 1` (`409 last_owner`). Two owners
  demoting each other at once: one succeeds (tested with threads).
- At most 50 members (`409 workspace_full`); a user belongs to at most 20 workspaces.
- Both copies of a membership (under the workspace and under the user) change together.
- First sign-in creates exactly one default workspace, even for concurrent sign-ins.

## Invites

- `POST /v1/workspaces/{ws}/invites {"email", "role"}` (owner). Expire after 7 days.
- No email is sent in v1 (no outbound email service). The invitee signs in with the
  invited address and sees it in `GET /v1/me/invites`, then
  `POST /v1/me/invites/{invite_id}/accept`.
- Accepting needs a **Cognito-verified** email equal to the invite's (case-insensitive).
  Google-only accounts have no verified email in the pool (their Google address is
  `custom:google_email`), so they cannot accept invites yet: `403 email_not_verified`.
- Invites addressed to someone else are `404`, never revealed.

## Cross-tenant suite

`tests/db/test_cross_tenant.py`: workspace A holds an agent, a run, a second member and a
pending invite. An outsider calls every `/v1` route at A's resources through the header,
through A's path, and with A's IDs in their own workspace. No response may contain any of
A's identifiers or names, and A's data must be unchanged afterwards. The route list comes
from the OpenAPI document: adding a `/v1` route without a case fails the suite.

Removing the membership check in `api/security.py` makes 13 of its cases fail
(checked 2026-12-12).

## Item layout

See `repositories/table.py`: `TENANT#<ws>` holds `WORKSPACE`, `MEMBER#<sub>`,
`INVITE#<id>`; `USER#<sub>` holds `PROFILE` (default workspace) and `MEMBER#<ws>`;
`INVITEE#<sha256 of email>` holds `INVITE#<ws>#<id>`.
