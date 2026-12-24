# ADR-0004c: Tool response filtering and the kill switch

- **Status:** Accepted. Extends ADR-0004a (shared tool gateway) and ADR-0004b (per-user
  gateway); applies ADR-0005 decision 3 (security policies stay live).
- **Date:** 2026-12-23
- **Evidence level:** Validated (offline tests; live runs `docs/research/task-10c/findings-10c.md`, F52–F57)
- **Related tasks:** Task 10c, 10c2, 10d, 11

## Context

Each published version may call only its own operations (ADR-0004a). Two gaps remained:

- A tool's whole response reached the model, including fields nobody declared (R3 F25:
  target response schemas do not trim).
- There was no way to stop a tool quickly for every version, for example when an API
  misbehaves or a schema turns out to expose too much.

Harness lifecycle hooks can allow or deny a call but cannot change its result, so
trimming needs the gateway's interceptor. The `Baggage` header with the AWS account ID
was also expected to be removable there (R3 F27, Task 10 F40).

## Decision

1. **One interceptor Lambda on both gateways**, `cordin-<stage>-tool-filter`, on
   REQUEST and RESPONSE, without request headers.
   - **Responses:** a `tools/call` result keeps only the fields its operation's 2xx JSON
     response schema declares, following `$ref`, `allOf`/`anyOf`/`oneOf` and arrays,
     then is capped at 20,000 bytes with a visible cut line.
   - **No schema:** the result passes whole, capped at 20 KB, and the revision carries a
     warning (owner's choice 2 a).
   - **Fails closed:** if the schema lookup fails, the result is replaced by an error
     result; nothing is logged from it. Errors and other MCP methods pass unchanged.
     **Amended by ADR-0010 (Task 10d):**
     - a schema over 5,000 nodes has its results withheld;
     - a value of another type than declared is not passed whole;
     - non-text blocks are withheld;
     - error messages are capped.
   - **Routing:** on the value of `gatewayResponse`, which is `null` on requests (F53).
   - The Lambda reads the gateways' targets to find each operation's schema; it can
     change nothing.
2. **Workspace kill switch.** Owners stop some or all operations of a connector:
   - `PUT /v1/workspaces/{ws}/connectors/{id}/block` with `operations`, or none for
     all, including later revisions; `DELETE …/block` removes it. Audited as
     `connector.blocked` and `connector.unblocked`.
   - One Cedar `forbid` per connector, named `block_<24 hex>`, covering every revision.
     `forbid` wins over every version's `permit`, so it applies to every version within
     about 10 s, and the tool disappears from the agent's tool list (F56).
   - Created with `IGNORE_ALL_FINDINGS`, because semantic checks reject a kill switch as
     "Overly Restrictive" (F54). Per-version permits keep `FAIL_ON_ANY_FINDINGS`.
   - Pruning rewrites the block before deleting old targets, and deleting a connector
     removes its block first, so a policy never names a missing tool.
3. **Catalog kill switch** for the platform owner only, for every workspace at once
   (owner's choice 4 a): `scripts/block_catalog_operation.py` writes
   `block_catalog_<id>` on the per-user gateway's engine. Exchanged tokens name the
   member, not the workspace, so it cannot be scoped narrower.
4. **Upload checks the gateway's media types** (F52): responses may use only
   `application/json`, `application/xml`, `multipart/form-data` or
   `application/x-www-form-urlencoded`; anything else is a 422 before AWS is called.
5. **GitHub catalog version 2** (`githubv2`) declares its response fields, so its
   results are trimmed. `githubv1` was deleted after the live check.
6. **Baggage stays** (owner's choice 3 a, F55). The gateway merges the interceptor's
   header with the harness's, so the account ID and runtime ARN reach shared connector
   APIs. Documented for connector owners. The interceptor's own `baggage` header and the
   `neutral_baggage` setting were removed in Task 10d (F66).
7. **The `before_tool_call` Lambda for built-in tools moves to Task 11** (owner's choice
   1 a); there are no built-in tools yet.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Trim in a harness lifecycle hook | Hooks can allow or deny, not change a result |
| Trim with target response schemas | The gateway does not trim to them (R3 F25) |
| Fail open when the schema lookup fails | A lookup error would send undeclared fields to the model |
| Kill switch in the interceptor, with its own block list | A second store, slower and less certain than a Cedar `forbid` |
| Kill switch by rewriting each version's permit | Changes approved versions' policies, which drift detection treats as out-of-band |
| Kill switch with `FAIL_ON_ANY_FINDINGS` | Refused as "Overly Restrictive" (F54) |
| Catalog kill switch per workspace | The per-user gateway's tokens carry no workspace |
| Replace the harness's Baggage in the interceptor | Not possible: the gateway merges the values (F55) |

## Evidence

- Live: `docs/research/task-10c/findings-10c.md` F52–F57.
- [Gateway interceptors](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors.html),
  [interceptor types and payloads](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html),
  [policy validation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-create-update-validation.html),
  [3LO `forceAuthentication`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-auth-ex-3lo.html).

## Consequences

- The model sees only declared fields; connector owners must declare response schemas
  to get trimming, and the revision's warnings say which operations lack one.
- Every tool call on both gateways depends on the filter Lambda. If it fails, tool calls
  fail (fail closed), as F53 showed.
- A kill switch takes about 10 s and is visible to the agent as a missing tool.
- Kill-switch policies skip the engine's semantic checks; Cordin generates them from
  known targets and operations only.
- Shared connector APIs receive the AWS account ID in `Baggage`.
- A member who revokes Cordin on GitHub cannot use GitHub tools again until they
  reconnect (F57). The reconnect path is ADR-0004d (Task 10c2).

## Open uncertainties

- Recovery after a revoked grant: resolved by ADR-0004d. The per-user gateway now
  passes request headers to the interceptor; the shared tool gateway still does not.
- A direct call to a blocked tool was not captured live (F56).
- The catalog kill-switch script was tested offline only.

## Acceptance test

- `infra/tests/test_tool_filter.py` (trimming, `$ref` and combinators, cap, fail closed,
  passthrough, routing with a null response), `test_tool_filter_stack.py` (both
  gateways, no request headers, read-only role)
- `backend/tests/db/test_kill_switch_api.py` (every revision, later revisions, pruning
  order, unblock, delete order, owners only, refusals, schema warnings)
- `backend/tests/unit/test_agentcore_tools.py::test_blocks_skip_semantic_checks_while_version_permits_keep_them`,
  `test_compiler_tools.py::test_a_block_forbids_the_actions_to_every_caller`
- `backend/tests/unit/test_connector_schema.py` (supported and unsupported media types,
  referenced responses)
- Live: `backend/spikes/t10c_policies.py run`
