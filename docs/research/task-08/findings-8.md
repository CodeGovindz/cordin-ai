# Task 8 live findings: the harness runner on a real harness

Run 2026-12-16 in the `cordin-dev` pool and us-east-1. Script:
`backend/spikes/t8_harness.py` (plus one-off probes recorded in the same file). Raw
results: [measurements.jsonl](measurements.jsonl). All temporary resources were deleted
afterwards (harness, `live` endpoint, role `cordin-t8-agent`, probe client, test user,
log groups); a check found none left. The `cordin-invoker` client stays (auth stack).

## Setup

- Harness `cordin_t8`: Nova 2 Lite, `maxTokens` 300, memory off,
  `allowedTools = []`, JWT inbound with `allowedClients` = BFF client, `cordin-invoker`,
  and a probe client. Idle session timeout 60 s, maximum lifetime 900 s.
- Endpoint `live`. Create and endpoint builds took 238 s each; an update took 238 s.
- Execution role: invoke one model (profile and foundation model ARNs), write its own
  log group, X-Ray, workload tokens for itself. Nothing else.
- Calls were made by the application's own `HarnessRunner` and `bearer_client_factory`.

## Results

| # | Probe | Result |
|---|---|---|
| L1 | User access token, "What is a unit test?" | Text, then `usage` (84 in / 35 out), then `done`. Meter matched. 10.9 s on a cold start, about 5 s afterwards |
| L1b | `StopRuntimeSession` with the runtime ARN | **Refused:** "managed by a harness and cannot be invoked directly. Use the StopRuntimeSession API with the relevant harness ID instead" |
| L1c | Same, with the harness ARN | Works. A second stop right after returns `ResourceNotFoundException`: the runner's stop ended the session |
| L2 | Client-credentials token from `cordin-invoker` | **Accepted.** Same answer and usage as L1 |
| L3 | User's refresh token revoked, then the old access token used | **Still accepted** (run completed 8 s after the revocation) |
| L4 | `allowedTools = []`: asked to use shell, then `todo_write` and `read` | No tool calls in three prompts. The model's text named tools, but it never called one |
| L4 control | Same harness updated to `allowedTools = ["read"]` (DEFAULT endpoint) | `read` called and executed. `live` (still on the old version, `[]`) made no tool call |

## Findings

**F29. Stop a harness session with the harness ARN.** `StopRuntimeSession` takes an
`agentRuntimeArn`, but for a harness it must be the harness ARN. The underlying runtime's
ARN (from `environment.agentCoreRuntimeEnvironment.agentRuntimeArn`) is rejected. The
first version of `HarnessRunner` used the runtime ARN; it now uses the harness ARN, and
`HarnessTarget` no longer carries a runtime ARN. Without the fix every session would
have stayed billed until its 60 s idle timeout.

**F30. Machine tokens work for API key runs.** A client-credentials access token from
`cordin-invoker` (scope `cordin-runtime/invoke`) is accepted when its client is in
`allowedClients`. Task 8 decision 1 holds.

**F31. The harness does not honour Cognito revocation.** An access token stayed usable
after its refresh token was revoked, so the harness checks only signature, issuer,
client and expiry (closes the register's open item). Access tokens live 15 minutes.
This is acceptable because users never hold a harness-accepted token (R2a F3): the BFF
checks the session on every request before it fetches a token, so a signed-out user
cannot reach a harness through Cordin. A token copied out of the backend would work
until it expires.

**F32. An empty `allowedTools` gives the agent no tools.** With `[]` the model called
no tool across three prompts, while the same harness with `["read"]` called `read`.
Omitting the field gives the default set, which includes `shell` (harness docs). So
Task 9's compiler always sends `allowedTools`, `[]` for agents without tools. Model text
about "available tools" is not evidence: it listed tools it could not call.

**F33. Runtime time per run.** Sessions lasted 5 to 11 seconds from invoke to stop
(the longest was the first, cold, start). At the conservative estimate of 128 micro-USD
a second that is $0.0006 to $0.0014 per run, about as much as the tokens. Cost Explorer
shows AgentCore usage a day late; compare then (open).

## Open

- Compare the runtime estimate with Cost Explorer for 2026-12-16 (about 8 runs).
