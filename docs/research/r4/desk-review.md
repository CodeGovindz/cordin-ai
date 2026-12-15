# R4 desk review: agent lifecycle and governance

Date 2026-12-15. Questions from the plan: lifecycle states, approvals, the pinning model,
deployment manifests, drift classes and retention. Output: ADR-0005, which Task 7
(versions, approval, audit) and Task 9 (publishing) build on.

Acceptance gate 4: "published versions stay stable despite connector, schema and policy
edits; drift is detected." So the core question is which parts of a published agent
AWS freezes, which parts stay live, and how we pin or watch the live ones.

## What AWS freezes and what stays live

### Frozen by a harness version

Each `UpdateHarness` creates an immutable version holding "all the configuration needed
for execution: model, system prompt, tools, memory, limits, and environment". A named
endpoint stays on its version until we repoint it
([versioning](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-versioning.html)).
`GetHarness` takes a `harnessVersion`, so we can read back what a version holds.

There is **no operation to delete a version** (the control plane has `CreateHarness`,
`UpdateHarness`, `DeleteHarness` and endpoint operations only; botocore model checked
2026-12-15). Versions accumulate up to 1,000 per harness (adjustable) until the harness
is deleted ([quotas](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html)).

### Referenced by the version, but live

| Dependency | Why it can change under a published version | Source |
|---|---|---|
| Gateway tools | The version stores the gateway ARN and `allowedTools`. The harness connects to the gateway on every invocation and gets the current tool list. Targets can be updated in place (`UpdateGatewayTarget`) | [tools](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html) |
| MCP server target tools | `DEFAULT` listing mode re-reads the server's `tools/list` on target update and on `SynchronizeGatewayTargets`. `DYNAMIC` mode reads it on every call. A static `mcpToolSchema` freezes the list (and then the target cannot be synchronized) | [MCP targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html) |
| Upstream API behaviour | A frozen schema does not stop the API behind it from changing its responses or rejecting old inputs. Response schemas do not trim (R3 F25) | R3 |
| Cedar policies | Evaluated live on every `tools/list` and `tools/call`, for every caller. Updates apply in about 10–15 s (R3 F23). The token carries the user and the client, not the agent or its version (R3), so a policy cannot target one agent version | R3 |
| Skills | Fetched again at every new session. A Git source has only `url`, `path` and `auth`: **no commit or tag field**. S3 sources are read from a URI we control. AWS skills come from a curated catalog that AWS updates | [skills](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-skills.html) |
| Built-in tool set | `allowedTools` omitted or `["*"]` means "the current recommended set", which "can gain new tools" | [tools](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html) |
| Model | A versioned model ID is fixed, but the model moves Active → Legacy → EOL. In Legacy, "existing customers may lose access after 15 days of inactivity"; after EOL, requests fail. Most models get 6 months of Legacy notice, some 45 days. `GetFoundationModel` returns `modelLifecycle` | [model lifecycle](https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle.html) |
| Managed harness runtime | AWS patches the "managed harness runtime code" (shared responsibility). Not visible to us per version | [security](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-security.html) |
| Memory, knowledge bases | Data that grows by design | plan (KB is a declared mutable dependency) |
| Anything changed outside Cordin | Anyone with IAM access can repoint an endpoint, update a target or a policy | |

## Proposed design

### 1. Lifecycle states

Two records, because content and AWS builds fail independently:

- **AgentVersion**: immutable content, a spec snapshot plus pinned dependencies. It is
  `active`, or `archived` once a dependency it pins has been deleted (see retention). An
  archived version can only be copied into a new draft.
- **Deployment**: one AWS build of one version, with its manifest:
  `building` → `awaiting_approval` (ready on `candidate`) → `live` → `previous` →
  `retired`. It can also end in `build_failed` or `rejected`.

The draft stays the mutable `Agent` record of Task 3. "Publish" means:

1. snapshot the draft into a version;
2. build it on `candidate` (about 4 minutes, ADR-0002);
3. run evaluations on `candidate` (Task 14, later);
4. approve the deployment;
5. flip the pointer.

Approval comes after the build so the approver signs off on what AWS actually built (the
manifest), not just on the content. When the workspace does not require approval (see
the decisions below), the person who published is recorded as the approver and step 4
happens at once. Rollback moves `previous` to `live` and needs no new approval, because
that deployment was approved and served before.

Until the endpoint quota rises, `candidate` cannot coexist with `live` and `previous`.
ADR-0002 leaves that choice to Task 9.

New permissions: `agent:publish`, `agent:approve` and `agent:rollback`. Who holds them is
decision 1 and 2 below.

### 2. Pinning model

Gate 4 says connector and policy edits must not change a published version. Cedar cannot
tell agent versions apart, and targets are mutable. So **a connector revision is an
immutable Gateway target**:

- Editing a connector's schema, credential setup or tool policies creates a new
  revision: a new target with a short generated name (for example `c7f3a2r4`) and its
  own Cedar policies. Existing targets are never updated in place.
- A version's `allowedTools` lists exact selectors to the revision targets it was built
  with (ADR-0004), so published versions keep the old revision until they are
  republished.
- MCP server targets always use a static `mcpToolSchema` captured when the revision is
  created. Synchronization and `DYNAMIC` mode would change the tool list under
  published versions.
- **Exception: security policies stay live.** Membership policies (ADR-0004) and
  emergency `forbid` policies (a kill switch for a tool) must apply to every version at
  once. They are audited events, not drift.

Other pins:

- Model: exact versioned model IDs only, from the capability registry.
- Built-in tools: explicit selectors only; never `*` or `@builtin`.
- Skills (none in v1): if added, published versions may use only S3 sources under
  content-addressed prefixes that we never overwrite. Git and AWS skills cannot be
  pinned, so they are not allowed in published versions.
- Knowledge bases and memory: declared mutable dependencies, recorded but not pinned.

Cost of this model:

- Each connector edit adds a target (about 10 s to create) and its policies (about 10 s
  each).
- Every retained revision uses one of the 100 targets per gateway, and its policies
  count toward the 200 KB policy limit per gateway (R3 F28).
- A membership change rewrites the member policy of every retained revision of that
  workspace's own connectors, not one policy per connector. Usually that means two
  revisions (`live` and `previous`).

### 3. Deployment manifest

One record per deployment, written before the build and completed after it:

- agent, version and draft revision, plus the spec hash;
- harness ID, harness version, endpoint name, and the SHA-256 of the exact
  `UpdateHarness` request we sent;
- execution role ARN, gateway ARN;
- per connector revision: target name, target ID, tool schema hash, and policy IDs with
  statement hashes;
- model ID and its `modelLifecycle` state at build time;
- approver, approval time, builder, build start and end times.

Runs record the manifest ID (Task 7 already plans this).

### 4. Drift classes

| Class | Example | Detection | Response |
|---|---|---|---|
| D1 Out-of-band AWS change | endpoint repointed, target or policy edited in the console | scheduled check compares the manifest with `GetHarnessEndpoint` (does `live` still point at the manifest's version?), `GetHarness` for that version, `GetGatewayTarget` and `GetPolicy` hashes | alert owners; block publishing for that agent until it is resolved |
| D2 Upstream tool change | MCP server adds, removes or changes a tool; an API changes its responses | compare the server's current `tools/list` fingerprint with the revision's pinned schema; track tool error rates per revision | notify; offer a new connector revision; published versions stay on the pinned schema |
| D3 Model lifecycle | model enters Legacy or has an EOL date | `GetFoundationModel` `modelLifecycle` for each model with a live deployment | warn at Legacy; require migration before EOL; note the 15-day inactivity risk |
| D4 Platform change | AWS updates the managed runtime or built-in tools | not directly observable | explicit tool selectors; no AWS skills; re-run evaluations on a schedule (Task 14) |
| D5 Mutable dependency | knowledge base content, memory | recorded in the manifest (ID, last sync time) | shown as mutable in the UI; not blocked |
| Not drift | membership or kill-switch policy change | audit log | intended effect on every version |

### 5. Retention

| Item | Rule | Why |
|---|---|---|
| AgentVersion records and manifests | kept while the agent exists | small; needed for audit and run history |
| Harness versions | cannot be deleted; 1,000 per harness | warn at 900; beyond that the agent needs a new harness (not designed in v1) |
| Endpoints | `live`, `previous`, `candidate` only (ADR-0002) | |
| Connector revision targets and their policies | delete when no deployment that is `building`, `awaiting_approval`, `live` or `previous` uses them | 100 targets per gateway; versions that lose a revision become `archived` |
| Run records | DynamoDB TTL, 90 days | history and debugging |
| Usage totals | monthly totals, 13 months | budgets (Task 6) |
| Audit log | append-only, 400 days (TTL) | covers a yearly review |
| CloudWatch log groups | 7 days (plan rule) | |
| On agent deletion | delete the harness (and with it its versions and endpoints) and the log groups; keep the audit entries | ADR-0002 lifecycle |

## Decisions needed from the owner

Owner's answers (2026-12-15): 1 (b), 2 builders too, 3 yes. Recorded in ADR-0005.

1. **Approval rule.** Every workspace starts with a single owner, so a strict
   two-person rule would stop a solo user from ever publishing. Options:
   - (a) A builder or owner publishes directly; nothing is approved.
   - (b) A workspace setting `require_approval`, off by default. When it is on, an
     owner other than the submitter must approve.
   - (c) Approval always required, but when the workspace has only one owner that owner
     may approve their own version, and the audit log marks it as self-approved.

   Recommendation: (b). It is simple, it lets a solo user publish, and teams get a real
   two-person rule.
2. **Who may roll back:** owners only, or builders too? Recommendation: builders too.
   Rollback restores an approved version and should be fast in an incident.
3. **Retention periods:** 90 days of run records and 400 days of audit log, or
   different numbers?

## Open behaviour the docs do not state (no spike needed now)

The design does not depend on these, so they become live tests in Task 10 instead of an
R4 spike:

1. What happens to an ACTIVE Cedar policy when its target is deleted. The design deletes
   a revision's policies before its target.
2. What a harness version does when a target in its `allowedTools` is gone. The design
   never serves an `archived` version.
3. Whether a deleted target's name can be reused. Revision names are generated and never
   reused.
4. Whether a static `mcpToolSchema` MCP target behaves like an OpenAPI target through a
   harness. Needed when Task 10 adds MCP connectors.
