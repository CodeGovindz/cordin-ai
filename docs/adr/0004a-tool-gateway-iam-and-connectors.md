# ADR-0004a: IAM sign-in on the tool gateway, and shared-credential connectors

- **Status:** Accepted. Amends ADR-0004 decisions 1 and 4 for workspace-owned connectors.
- **Date:** 2026-12-20
- **Evidence level:** Validated (offline tests; live run `docs/research/task-10/findings-10.md`, F38–F44)
- **Related tasks:** Task 10, 10b, 10c

## Context

ADR-0004 planned one shared gateway with JWT sign-in, and a Cedar policy per
workspace-owned target listing the workspace's member subs. Two things changed:

- API key runs carry a `cordin-invoker` machine token, not a user (ADR-0008). Behind a
  JWT gateway a harness exchanges the caller's token before loading tools, and a failed
  exchange fails the tool load (R2b F11), so API key runs could not use tools at all.
- A shared-credential connector acts as the workspace, not as a user. Anyone allowed to
  run the agent (any member role, or an API key listing it) uses the workspace's key
  through it. The question is which **agent** may call which operations, not which
  user.

## Decision

1. **The tool gateway `cordin-<stage>-tools` uses `AWS_IAM` sign-in.** The harness tool
   entry is `{"type": "agentcore_gateway", "name": "tools", "config": {"agentCoreGateway":
   {"gatewayArn": ..., "outboundAuth": {"awsIam": {}}}}}`, so each agent calls it with
   its own execution role. Only agent roles may call it: `InvokeGateway` is in the
   permissions boundary for `gateway/cordin-<stage>-tools-*` only, and each role's own
   policy names the one gateway.
2. **One Cedar policy per published version that has tools**, named
   `<harness name>_v<version>`, in ENFORCE mode:
   `permit(principal == AgentCore::IamEntity::"arn:aws:sts::<account>:assumed-role/<role>",
   action in [<target>___<operation>, ...], resource == AgentCore::Gateway::"<arn>");`.
   Default deny covers every other caller and tool (F38).
   - The policy is created before the harness version that relies on it, and its ID and
     statement hash go into the manifest.
   - Policies of versions that no live, previous or candidate deployment runs are deleted
     after each build and promotion. Agent deletion deletes them first.
   - **Changed from the approved design (one policy per agent):** a statement is limited
     to 10,000 characters. The largest allowed spec (5 connectors × 20 operations of 40
     characters) needs about 8,300 for one version, so one policy for three retained
     versions could not hold it.
3. **Exact selectors stay** (ADR-0004 decision 3): `@tools/<target>___<operation>`, one
   per pinned operation. Selectors and Cedar each deny what the other would miss.
4. **A connector** is an uploaded OpenAPI 3.0/3.1 JSON document plus an API key (header
   or query parameter, optional prefix) or no credential.
   - The server URL must be public HTTPS on port 443, a host name (not an IP), outside
     local, internal and AWS domains, and resolve only to global addresses. One server,
     no server variables, local `$ref` only, at most 20 operations and 100 KB.
   - Each schema edit is a new **revision** and a new gateway target named `r` + 10 hex,
     never reused and never updated (ADR-0005 decision 3).
   - The key is a Secrets Manager secret `cordin/<stage>/connectors/<ws>/<connector>`,
     read by an API key credential provider `cordin-<stage>-<connector>` with an
     `EXTERNAL` source (F39). The backend writes the secret and never reads it. A new key
     reaches every revision at once and is audited, not versioned.
   - At most 5 connectors per workspace (owner's choice; $0.40 a month each).
5. **Versions pin revisions.** A version stores, for each connector, the revision, target
   name and ID, schema hash and operations. The same transaction checks that each pinned
   revision is still its connector's current one.
6. **Retention** (ADR-0005): a revision older than the current one is deleted, with its
   target, once no live, previous or candidate deployment uses it; versions that pinned
   it become `archived`. A connector in use cannot be deleted.
7. **Permissions:** owners create, revise, change keys and delete; builders and owners
   read and attach connectors to agents; viewers see none.
8. **Drift (D1)** compares, for the live, previous and candidate deployments: the
   endpoint's version, the harness version's role, `allowedTools` and gateway, each
   pinned target's status and schema hash, and the policy's statement hash. D1 blocks
   publishing; a model that is not ACTIVE (D3) is reported but does not (F43).
9. **Test chat on a draft runs without tools.** A deployment awaiting approval can be
   tested with its real tools on `DEFAULT` (F41), which serves the newest harness
   version, the candidate's, for as long as it is the candidate.
10. **Deferred to Task 10c:** response trimming and dropping the `Baggage` header (F40),
    both with a gateway interceptor.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| JWT sign-in on this gateway, member subs in Cedar (ADR-0004 decision 4) | API key runs fail tool loading (R2b F11). The user's identity adds nothing to a workspace credential |
| One Cedar policy per agent, covering its retained versions | Does not fit the 10,000-character statement limit for the largest spec |
| Update targets in place on a schema edit | Changes published versions (ADR-0005) |
| `MANAGED` credential provider (AgentCore stores the key) | The key would pass through the AgentCore API; with `EXTERNAL` the backend writes it once to Secrets Manager and the gateway role alone can read it |
| Fetch schemas from a URL | The backend would make requests to user-chosen addresses (SSRF) |

## Evidence

- Live: `docs/research/task-10/findings-10.md` F38–F44.
- Principal format: [principal-scoped policies](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/example-policies-principal.html).
- API key outbound auth and the gateway role's grants:
  [outbound authorization](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html).

## Consequences

- API key runs and member runs use tools the same way.
- Per-user OAuth connectors (Task 10b) need a second gateway with JWT sign-in; this one
  stays IAM-only.
- Every publish of a version with tools writes one policy (about 10 s). The engine's
  limit of 1,000 policies (fixed) is shared by every agent in every workspace, at most
  3 per agent: about 330 agents with tools before a second gateway and engine are
  needed (ADR-0004 decision 8).
- The gateway's 100 targets are shared the same way: 5 connectors per workspace, each
  with one to three retained revisions.
- Every connector's API sees `Baggage` with the account ID until Task 10c.

## Open uncertainties

- Whether a model can call a tool that is neither selected nor permitted by naming it.
  Both checks should deny it; not tested live. Task 10c.

## Acceptance test

- `tests/unit/test_compiler_tools.py::test_the_policy_permits_exactly_the_versions_operations_to_its_role`
- `tests/unit/test_compiler_tools.py::test_tools_become_one_gateway_entry_and_exact_selectors`
- `tests/unit/test_connector_schema.py` (SSRF and schema rules)
- `tests/db/test_connectors_api.py::test_revisions_stay_while_a_retained_deployment_uses_them`
- `tests/db/test_connectors_api.py::test_a_version_cannot_pin_a_revision_that_was_replaced_meanwhile`
- `tests/db/test_invoke_harness.py::test_drift_blocks_publishing`
- `tests/db/test_cross_tenant.py` (connector routes, and attaching another workspace's connector)
- Live: `backend/spikes/t10_tools.py run`
