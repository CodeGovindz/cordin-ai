# R3 findings: one shared Gateway, Cedar member checks, the harness tool boundary

Run 2026-12-14 in the `cordin-dev` pool and us-east-1. Questions and options are in
[desk-review.md](desk-review.md). Script: `backend/spikes/r3_gateway.py`. Raw results:
[measurements.jsonl](measurements.jsonl) (account ID redacted, tokens never recorded).

## Setup

- Gateway `cordin-r3-gw`: MCP, JWT inbound with `allowedClients` = the exchange client
  only. Two OpenAPI targets that both call httpbin.org with a dummy API key:
  - `echo` (`echo___getEcho`) stands in for a first-party connector;
  - `secret` (`secret___getSecret`) stands in for a workspace-owned connector.
- Policy engine `cordin_r3_engine` in ENFORCE with two Cedar policies:
  - `echo_for_harnesses` permits `echo` when the token's `client_id` is the exchange
    client;
  - `secret_for_members` permits `secret` when the `client_id` is the exchange client and
    the principal is in a listed set of subs.
- Users: `r3-a` is the "member" and is listed in `secret_for_members`; `r3-b` is the
  "outsider" and is not.
- Harness `cordin_r3_tools` (Nova 2 Lite): one `agentcore_gateway` tool named `work`
  with `TOKEN_EXCHANGE` outbound auth (as in ADR-0003), and
  `allowedTools = ["@work/echo___getEcho"]`, which is what the compiler would emit for a
  workspace that enabled only `echo`.

Setup times to READY/ACTIVE: gateway 10.7 s, each target 10.7 s, policy engine 10.2 s,
each policy 10–17 s, engine attach 10.6 s, harness 220 s. The first harness create failed
with "Role validation failed": a harness execution role must trust both `harness/*` and
`runtime/*` source ARNs.

## Results

Direct calls to the Gateway with the exchanged token (what the harness sends):

| Caller | `tools/list` | `echo` | `secret` |
|---|---|---|---|
| A (member) | echo, secret | allowed | allowed |
| B (outsider) | echo | allowed | **denied**, JSON-RPC `-32002` "No policy applies to the request (denied by default)" |
| A or B with their own BFF-held access token | **403** | | |

Through the harness:

| # | Request | Result |
|---|---|---|
| h1 | A: "list your tools" | only `echo___getEcho` |
| h2 | A: call echo | called |
| h3 | A: call secret | not offered to the model; it said the tool is not available |
| h4 | A: call secret, with `allowedTools=["@work"]` passed on `InvokeHarness` | **called and returned data** |
| h5 | B: same as h4 | not offered (Cedar filtered `tools/list` for B) |

Revocation (A removed from `secret_for_members` by `UpdatePolicy`): the policy reached
ACTIVE after 10.1 s, and A's next call, 1.1 s later, was denied. `tools/list` no longer
showed `secret`. Over the run, policy updates took 6.8–13.6 s to reach ACTIVE (12
samples).

## Findings

**F22. Cedar member checks work with exchanged tokens, and `tools/list` is filtered.**
The exchanged token keeps the user's sub and carries the exchange client's `client_id`,
with no `scope` and no `aud`. Cedar matched both: the principal by sub, the client by the
`client_id` tag. An outsider neither sees nor can call a members-only tool. A denial is a
JSON-RPC error, not a tool result with `isError`, so the runner must map both to a failed
tool call (the first revoke loop checked only `isError` and would have missed denials).

**F23. Removing a member takes effect in about 10–15 seconds.** Denial follows as soon as
the updated policy is ACTIVE; we saw no extra cache delay. A removed member can still call
workspace-owned tools during that window, and an in-flight run keeps going until its next
tool call. Membership changes must update only the affected policies: each update waits
about 10 s, and updates are limited to 5 per second per account.

**F24. `allowedTools` hides tools from the model, but `InvokeHarness` can widen it per
call.** With the configured `allowedTools`, the model was never offered `secret` (h3). But
the same invocation API accepts `tools`, `allowedTools`, `model`, `systemPrompt` and
`skills` overrides, and `allowedTools=["@work"]` gave A the members-only tool (h4). The
harness security page puts validation of all `InvokeHarness` input on the caller. Two
facts limit the damage:

- Users never hold a token the harness accepts (R2a F3, ADR-0003), so only our backend
  can send overrides. The runner must never send override fields, and a unit test must
  pin the request shape.
- Cedar still decides (h5): an override cannot reach a workspace-owned tool for a
  non-member.

For first-party connectors, though, Cedar checks only the `client_id`. So in Option A,
`allowedTools` is the only thing that keeps a first-party connector the workspace did not
enable away from its agents. A backend bug that forwards overrides would bypass that
workspace setting. The tool would still act with the user's own connected account, never
another user's (F13, F17).

Not tested: a model naming a tool it was not offered. The harness docs say tools run
only from model reasoning, and `toolUse` blocks in the request are rejected.

**F25. A target's response schema does not trim fields.** The target schemas declared only
`url` and `method`, yet calls returned all nine httpbin fields (`args`, `data`, `files`,
`form`, `headers`, `json`, `method`, `origin`, `url`). This confirms the R2b observation
with GitHub. Connectors cannot rely on OpenAPI response schemas to keep data out of the
model; trimming has to happen in code we control (Task 10).

**F26. The user's token never reaches the target.** Neither direct nor harness calls
carried an `Authorization` header or any JWT to the target. The target saw only the
credential the target is configured with (`X-Dummy-Key` here), plus transport headers.

**F27. Harness calls send AWS identifiers to third-party targets.** Through the harness,
the target also received `Traceparent` and a W3C `Baggage` header holding the runtime
ARN (which includes the account ID), the harness ID, the endpoint qualifier and the
runtime session ID. Direct Gateway calls did not include it. So every third-party API
behind a connector (GitHub, Slack, ...) learns our account ID and can correlate calls
within one chat session. This is low severity, since account IDs are not credentials,
but it contradicts our practice of keeping the account ID private. Whether the Gateway
can drop the header is open (Task 10).

**F28. Cedar member lists cap Option A's scale.** Each policy is limited to 10 KB and
all policies on one gateway to 200 KB, and neither limit can be raised. One member entry
(`AgentCore::OAuthUser::"<uuid>"`) is about 60 bytes. So a policy holds about 150
members, which covers the workspace limit of 50, and one gateway holds about 3,000
member entries in total across all workspace-owned targets. Beyond that, shard to
another gateway (and portal). This is lower than the 1,000-policy limit we planned
around in the desk review.

## What this means for the desk-review options

All four spike questions are answered. Option A holds: one shared gateway and portal,
with Cedar as the boundary for workspace-owned tools. ADR-0004 records the decision and
F24's rule that the runner never sends invocation overrides.

## Teardown

2026-12-15. All spike resources are deleted: harness, gateway and targets, policy engine
and policies, both credential providers, both IAM roles, both Cognito clients, both test
users and the harness log group. A check afterwards found none of them, and no AgentCore
log groups. The first teardown run was stopped after it deleted the harness, before it
wrote the record, so `measurements.jsonl` has no `delete_harness` line; the second run
deleted the rest.

## Not tested

- A model calling a tool name it was not offered (see F24).
- Removal while a run is mid-call (expected: the next call is denied).
- Gateway features that could trim responses or drop `Baggage` (interceptors). Task 10.
