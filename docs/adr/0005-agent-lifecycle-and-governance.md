# ADR-0005: Agent lifecycle, approval, pinning, drift and retention

- **Status:** Accepted
- **Date:** 2026-12-15
- **Evidence level:** Accepted design (AWS behaviour from documentation and the botocore
  model, `docs/research/r4/desk-review.md`; builds on R1 and R3 measurements)
- **Related tasks:** R4, Task 6 (usage retention), Task 7 (versions, approval, audit),
  Task 9 (publishing), Task 10 (connector revisions, drift check), Task 14 (evaluations)

## Context

Acceptance gate 4 requires that published versions stay stable despite connector, schema
and policy edits, and that drift is detected. A harness version freezes the model,
prompt, tool configuration and limits. But several things it refers to stay live:

- the harness fetches the Gateway's tool list on every call, and targets can be edited
  in place;
- Cedar policies apply to every caller and cannot tell agent versions apart (R3);
- skills are fetched again at every new session, and Git sources have no commit field;
- models move from Active to Legacy to end-of-life.

Harness versions cannot be deleted; they accumulate up to 1,000 per harness. Every
workspace starts with one owner (Task 5d).

## Decision

### 1. Records and states

- **Draft**: the mutable `Agent` record (Task 3).
- **AgentVersion**: an immutable snapshot of the draft plus its pinned dependencies.
  It is `active`, or `archived` once a dependency it pins has been deleted. An archived
  version can only be copied into a new draft.
- **Deployment**: one AWS build of one version, with its manifest.
  `building` → `awaiting_approval` (its harness is ready) → `promoting` (Task 9,
  ADR-0009: the harness is checked) → `live` → `previous` →
  `retired`, or it ends in `build_failed` or `rejected`.

Publishing: snapshot the draft into a version → build on `candidate` → (evaluations,
Task 14) → approve → flip the routing pointer (ADR-0002). Approval comes after the build,
so the approver signs off on the manifest of what AWS built.

### 2. Approval and permissions

| Permission | Viewer | Builder | Owner |
|---|---|---|---|
| `agent:publish` (start a deployment) | | yes | yes |
| `agent:approve` (approve or reject one) | | | yes |
| `agent:rollback` (`previous` → `live`) | | yes | yes |
| `workspace:settings` (change `require_approval`) | | | yes |

- **Workspace setting `require_approval`, off by default.**
  - When it is off, the publisher is recorded as the approver, and the deployment goes
    live once it is built.
  - When it is on, an owner other than the publisher must approve.
- **No deadlock.** The setting can be turned on only while the workspace has at least
  two owners. While it is on, demoting or removing an owner is refused if fewer than two
  would remain. This is checked in the same DynamoDB transaction as the existing
  last-owner rule.
- **Rollback needs no new approval.** It restores a deployment that was approved and
  served before. Builders may roll back so an incident is not blocked on an owner.
- Every publish, approval, rejection, rollback and settings change is written to the
  audit log with the actor's sub.

### 3. Pinning

- **A connector revision is an immutable Gateway target.**
  - Editing a connector's schema, credential setup or tool policies creates a new target
    with a generated short name that is never reused, plus its own Cedar policies.
  - Targets are never updated in place.
  - A version's `allowedTools` names exact revision targets (ADR-0004).
- **MCP server targets use a static `mcpToolSchema`** captured when the revision is
  created. We never use `SynchronizeGatewayTargets` or `DYNAMIC` listing mode for
  published revisions.
- **Security policies stay live by design.** Membership policies (ADR-0004) and
  emergency `forbid` policies (a kill switch for a tool) apply to every version at once.
  They are audited changes, not drift. A membership change rewrites the member policy of
  every retained revision of that workspace's own connectors.
- **Model:** an exact versioned ID from the capability registry.
- **Built-in tools:** explicit selectors only, never `*` or `@builtin`.
- **Skills** (none in v1): only S3 sources under content-addressed prefixes that are
  never overwritten. Git and AWS skills are not allowed in published versions.
- **Knowledge bases and memory** are declared mutable dependencies, recorded in the
  manifest but not pinned.

### 4. Deployment manifest

Written before the build and completed after it. It records:

- agent ID, version ID, draft revision and spec hash;
- harness ID, harness version, endpoint, and the SHA-256 of the exact `UpdateHarness`
  request;
- execution role ARN and gateway ARN;
- for each connector revision: target name and ID, tool schema hash, and policy IDs with
  statement hashes;
- model ID and its `modelLifecycle` state at build time;
- publisher, approver, whether it was self-approved, and the build and approval times.

Every run records its manifest ID.

### 5. Drift classes

| Class | Detection | Response |
|---|---|---|
| D1 Out-of-band AWS change (endpoint repointed, target or policy edited outside Cordin) | Scheduled check compares the manifest with `GetHarnessEndpoint`, `GetHarness` for the version, `GetGatewayTarget` and `GetPolicy` hashes | Alert owners; block publishing for the agent until resolved |
| D2 Upstream tool change | Compare the upstream `tools/list` fingerprint with the pinned schema; tool error rate per revision | Notify; offer a new revision; published versions stay pinned |
| D3 Model lifecycle | `GetFoundationModel` `modelLifecycle` for models with live deployments | Warn at Legacy; require migration before EOL |
| D4 AWS platform change (managed runtime, built-in tools) | Not observable directly | Explicit selectors; no AWS skills; scheduled evaluations (Task 14) |
| D5 Mutable dependency (knowledge base, memory) | Recorded in the manifest | Shown as mutable; not blocked |

### 6. Retention

| Item | Rule |
|---|---|
| AgentVersion records and manifests | Kept while the agent exists |
| Harness versions | Cannot be deleted. Warn at 900 of 1,000 per harness |
| Harnesses | One per `live`, `previous` and candidate deployment; others are deleted (ADR-0009, amendment) |
| Connector revision targets and policies | Deleted (policies first) when no deployment that is `building`, `awaiting_approval`, `live` or `previous` uses them. Versions that pinned them become `archived` |
| Run records | DynamoDB TTL, **90 days** |
| Usage totals | Monthly, 13 months (Task 6) |
| Audit log | Append-only, DynamoDB TTL **400 days** |
| CloudWatch log groups | 7 days |
| Agent deletion | Delete the harness (its versions and endpoints go with it) and its log groups; keep audit entries |

## Alternatives considered

| Option | Why not chosen |
|---|---|
| No approval step at all | Teams get no two-person rule |
| Approval always required, sole owner self-approves | Adds a step for every solo user and gives a two-person rule in name only |
| Approve the version before building | The approver would not see what AWS built (manifest, resolved IDs) |
| Update Gateway targets in place and accept the change | Every connector edit would reach all published versions at once (gate 4) |
| Encode agent versions in Cedar policies | The token carries no agent or version (R3), so Cedar cannot match on one |
| Owners only may roll back | Slows incident response; the target deployment was already approved |
| Allow Git skills and trust the repository not to change | The source has no commit or tag field, and skills are fetched again every session, so the content can change under a published version |

## Evidence

- Version contents, endpoint behaviour and build times:
  [harness versioning](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-versioning.html);
  ADR-0002 (R1).
- No version delete: `bedrock-agentcore-control` operations in botocore, checked
  2026-12-15.
- Live tool resolution and the "recommended set can gain new tools" note:
  [harness tools](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html).
- Skill re-fetch per session and source fields:
  [harness skills](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-skills.html).
- MCP listing modes and static schemas:
  [MCP server targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html).
- Policy validation against gateway schemas:
  [create and update validation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-create-update-validation.html).
- Model states and the 15-day inactivity rule:
  [model lifecycle](https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle.html).
- Policy timing and limits: R3 F23, F28.

## Consequences

- Published agents keep their tool schemas and policies until they are republished.
  Each connector edit costs a new target and its policies (about 10 s each) and uses
  target quota until old revisions are released.
- Kill switches and membership changes reach every version within about 15 s (R3 F23).
- A drift check (Task 10) and a model lifecycle check need a scheduled job.
- Publishing takes several minutes (build) plus any wait for an approver.
- An agent near 1,000 harness versions needs a migration path; not designed in v1.

## Implementation notes (Task 7a, 2026-12-15)

- Built as designed, with `LocalBuilder` until Task 9 (owner's choice): a build finishes
  within the request and published versions run on the local runner. The publish API
  already returns `202`, so the AgentCore builder can make it asynchronous without
  changing the contract.
- The routing pointer moved from Task 9 to Task 7, because approval and invoke need it.
- The audit log covers members, invites, settings and budget changes as well (owner's
  choice). Only owners can read it.
- Owner's choices: owners delete published agents; viewers can invoke published agents
  (Task 7b).
- Tests: `tests/db/test_publishing_api.py`, `test_lifecycle_repository.py`, and 11 new
  cross-tenant cases. Runbook: `docs/runbooks/task-07a-publishing.md`.

## Open uncertainties

Live tests in Task 10. The design does not depend on their answers:

- what happens to an ACTIVE policy when its target is deleted;
- what a harness version does when a target in its `allowedTools` is gone;
- whether a deleted target's name can be reused;
- whether a static-schema MCP target behaves like an OpenAPI target through a harness.

## Acceptance test

- Task 7: `tests/unit/test_lifecycle.py::test_deployment_state_transitions`,
  `tests/db/test_approval.py::test_require_approval_needs_another_owner`,
  `test_cannot_drop_below_two_owners_while_approval_required`,
  `tests/db/test_audit_log.py::test_publish_approve_rollback_are_audited`.
- Task 9: `tests/unit/test_manifest.py::test_manifest_hashes_exact_request`.
- Task 10: `tests/db/test_connectors_api.py::test_a_new_schema_is_a_new_target_and_unused_old_ones_go`,
  `test_revisions_stay_while_a_retained_deployment_uses_them`,
  `tests/unit/test_agentcore_tools.py::test_drift_finds_out_of_band_changes`; live, an
  out-of-band policy edit was detected (`docs/research/task-10/findings-10.md` F43).
