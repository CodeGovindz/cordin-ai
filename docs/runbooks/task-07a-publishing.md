# Task 7a runbook: versions, publishing, approval, rollback, audit log

Design: [ADR-0005](../adr/0005-agent-lifecycle-and-governance.md). Until Task 9 a
"build" completes at once (`LocalBuilder`). The manifest's AWS fields (`harness_id`,
`harness_version`, `endpoint`, `request_sha256`, `model_lifecycle`) stay empty until
then.

## The flow

1. **Snapshot the draft:** `POST /v1/agents/{id}/versions` with `If-Match: "<revision>"`
   (the agent's ETag). You get version `1`, `2`, ... with the spec and its SHA-256.
   Editing the draft later never changes a version. Missing `If-Match`: 428. Stale: 412.
2. **Publish:** `POST /v1/agents/{id}/deployments {"version": 1}` returns `202` and the
   deployment:
   - workspace without approval: `live`, `self_approved: true`, approver = publisher;
   - workspace with approval: `awaiting_approval`, waiting for another owner.
   Only one deployment per agent can be in progress: a second one gets
   `409 deployment_in_progress`.
3. **Approve or reject** (owners): `POST .../deployments/{dep}/approve`, or
   `.../reject {"reason": "..."}`. With approval required, the publisher cannot approve
   their own deployment (`403 self_approval_not_allowed`).
4. **Go live:** the new deployment becomes `live`, the old `live` becomes `previous`,
   and the old `previous` becomes `retired`.
5. **Roll back** (builders and owners): `POST /v1/agents/{id}/rollback` swaps `live` and
   `previous`. Nothing is rebuilt. Running it again swaps back.
   With no `previous`: `409 no_previous_deployment`.

`GET /v1/agents/{id}/deployments` lists deployments, newest first, with the current
`live`, `previous` and `candidate` IDs.

## Requiring approval

`PUT /v1/workspaces/{ws}/settings {"require_approval": true}` (owners).

- Refused unless the workspace has at least two owners: `409 approval_needs_two_owners`.
- While it is on, demoting or removing an owner (or an owner leaving) is refused if it
  would leave fewer than two: same error. Turn approval off first.
- `GET /v1/workspaces/{ws}` shows `require_approval`.

## Roles

| | viewer | builder | owner |
|---|---|---|---|
| Read versions and deployments | ✓ | ✓ | ✓ |
| Create versions, publish, roll back | | ✓ | ✓ |
| Approve, reject | | | ✓ |
| Delete an agent that is not published | | ✓ | ✓ |
| Delete a published agent | | | ✓ |
| Change settings, read the audit log | | | ✓ |

Deleting an agent removes its versions and deployments as well. An agent with a
deployment in progress cannot be deleted (`409 deployment_in_progress`).

## Audit log

`GET /v1/workspaces/{ws}/audit?limit=50&cursor=...` (owners), newest first. Each entry
has `action`, `actor` (Cognito sub), `target` and `details`. Actions:

- members: `member.role_changed`, `member.removed`;
- invites: `invite.created`, `invite.revoked`, `invite.accepted`;
- workspace: `workspace.settings_changed`, `workspace.budget_changed`;
- agents: `agent.deleted`, `version.created`, `deployment.started`,
  `deployment.build_failed`, `deployment.approved`, `deployment.rejected`,
  `agent.rolled_back`.

Each entry is written in the same DynamoDB transaction as its change. Entries expire
after 400 days.

## Concurrency (what the tests show)

- Five concurrent publishes start exactly one deployment.
- A concurrent approval and rollback: exactly one wins, and the pointer and the
  deployment states agree afterwards.
- Six concurrent snapshots never share a version number.
- If approval is switched on between the service's check and the write, the approval
  transaction itself refuses the self-approval.
- Two independent guards protect the pointer: the generation condition and each
  deployment's current-state condition. Removing either one alone still passes the race
  tests. Removing both fails three of them (checked 2026-12-15).

## Item layout

`TENANT#<ws>#AGENT#<agent>` holds `VERSION#000001...`, `DEPLOYMENT#<dep_id>` and
`POINTER` (`live`, `previous`, `candidate`, `generation`, `last_version`).
`AUDIT#<ws>` holds the audit entries. The `require_approval` flag is on the
`TENANT#<ws>` / `WORKSPACE` item.
