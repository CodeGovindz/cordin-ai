# ADR-0002: Harness versions, endpoints and rollback

- **Status:** Accepted
- **Date:** 2026-12-12
- **Evidence level:** Validated (R1 spike, `docs/research/r1/measurements.jsonl`; Cost
  Explorer readings below)
- **Related tasks:** R1, Task 7 (versions and manifests), Task 8 (HarnessRunner), Task 9
  (publish and rollback)

## Context

Each Cordin agent runs on its own AgentCore Harness. Publishing must not interrupt
current users, and rollback must be fast and safe. R1 measured how harness versions and
endpoints behave, and what retaining them costs, before we design publishing.

## Decision

1. **One harness per agent.** Each harness update creates an immutable version.
2. **Three named endpoints per harness, all pre-built:**
   - `live`: serves published traffic;
   - `previous`: the last published version, kept warm for rollback;
   - `candidate`: a new version under test or evaluation.

   `DEFAULT` never serves published traffic, because every harness update moves it.
3. **Rollback is our routing pointer, not an AgentCore change.** The backend stores, per
   agent, which endpoint receives published traffic (a DynamoDB conditional write with a
   generation number). Rolling back flips the pointer from `live` to `previous`. It takes
   effect on the next request, with no build.
4. **Publishing is asynchronous.** It builds a version and points `candidate` at it (each
   about 4 minutes), runs evaluations, then swaps the pointer. Repointing `live` or
   `previous` to another version is also a full build, so it happens off the request
   path.
5. **Chat sessions are pinned to one endpoint.** A session ID used on another endpoint
   silently starts a new conversation. So a rollback or publish starts new conversations
   for users mid-chat, and the UI says so. The run record stores the endpoint that served
   each session.
6. **Retained versions and endpoints are free to keep.** Measured idle cost was zero (see
   Evidence), so we keep `previous` warm instead of rebuilding on rollback.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Roll back by repointing `live` to the old version | A full build of about 220 s during an incident; the pointer flip is immediate |
| One shared harness with the agent's config per invoke | Rejected in planning: loses per-agent execution roles (R2a F3 makes those required) and per-agent versions |
| Keep only `live`, rebuild on rollback | Slower rollback, no cost saving (idle endpoints cost nothing) |
| Serve published traffic from `DEFAULT` | It moves with every update, so a draft change would reach users |

## Evidence

From R1 (2026-12-08, harness `cordin_r1_spike`, Nova 2 Lite):

| Operation | Time to ready |
|---|---|
| Create harness | 207 s |
| Update (new version), no other update running | 227–228 s |
| Update while another update was in progress (duplicate-run incident) | 443–673 s |
| Create endpoint (`live`, `previous`) | 217–227 s |
| Repoint an endpoint to another version | 217 s |

- **Endpoint quota:** a fourth endpoint (`candidate`, beside `DEFAULT`, `live` and
  `previous`) failed with "maxEndpointsPerAgent limit exceeded (402)". The account limit
  is 3 named endpoints per agent plus `DEFAULT`, lower than documented. An increase to 11
  (L-9B442722) has been open since 2026-12-08 (`CASE_OPENED`).
- **Agents per account:** 100; an increase to 1000 (L-F4575653) is open (`CASE_OPENED`).
- **Session across endpoints:** the same session ID on `previous` after `live` did not
  remember the conversation.

Cost (Cost Explorer, usage before credits, service "Amazon Bedrock AgentCore"):

| Day (UTC) | Harnesses and endpoints held | AgentCore charges |
|---|---|---|
| 2026-12-08 | R1 harness + 3 endpoints (active testing), R2 harness | $0.0265 (runtime memory and vCPU while sessions ran) |
| 2026-12-09 | same, plus R2 Gateway (active testing) | $0.0238 |
| 2026-12-10 | R1 harness, 7 versions, 3 ready endpoints, idle | **$0.0000** |
| 2026-12-11 | same, idle | **$0.0000** |

Billing is per active session (vCPU-hours and GB-hours). A harness, its versions and its
endpoints cost nothing while no session runs. All usage in the account so far was
covered by credits.

## Consequences

- Rollback is a pointer write: fast, cheap, and testable without AWS.
- Publishing takes minutes: the API returns `202` with a publish job (Task 9).
- Until the endpoint quota rises, `candidate` cannot coexist with `live` and
  `previous`. Task 9 must build the candidate on `previous` (after copying the pointer
  rules) or wait for the quota. Decided in Task 9 once the quota request resolves.
- Each agent's harness, three endpoints and CloudWatch log groups must be deleted when
  the agent is deleted (Task 9 lifecycle). The log groups have no expiry by default;
  Task 15 sets retention.

## Amendment (2026-12-17, Task 9)

- **Quota correction:** the account allows `DEFAULT` plus **two** named endpoints per
  agent (the quota value 3 includes `DEFAULT`); the R1 failure above was the third
  named endpoint. The Evidence line "3 named endpoints plus `DEFAULT`" was wrong.
- **How Task 9 lives with it (ADR-0009):** two slots, `slot_a` and `slot_b`, hold `live`
  and `previous`; the pointer says which is which. A new version is built and testable on
  `DEFAULT`, then promoted onto the slot that is not live after approval. Rollback stays
  a pointer flip: measured 0.02 s, with v1 answering 11.6 s later (gate 3).
- Acceptance tests: `tests/db/test_publish_worker.py`, `tests/db/test_invoke_harness.py`,
  live `spikes/t9_publish.py run`.

## Open uncertainties

- The endpoint quota request. If refused, Task 9 uses two endpoints (`live`,
  `previous`) and builds candidates on `previous`.
- Whether idle cost stays zero at higher version counts (measured with 7 versions).

## Acceptance test

Task 9: `tests/unit/test_routing_pointer.py::test_rollback_flips_pointer_without_build`
and `tests/aws/test_publish.py::test_publish_then_rollback` (`-m aws`).

## Amendment (2026-12-26)

Cordin no longer creates named endpoints: each deployment has its own harness, called on
`DEFAULT` (ADR-0009, amendment). Rollback stays a pointer flip with no build.
