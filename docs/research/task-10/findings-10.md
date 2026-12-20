# Task 10 live findings: shared-credential connectors through the tool gateway

Run 2026-12-20 in us-east-1. Script: `backend/spikes/t10_tools.py run`, which uses the
application's own `ConnectorService`, `PublishingService`, `AgentCoreBuilder`,
`RunService` and `HarnessRunner`, with DynamoDB Local for Cordin's records. Runs used the
API key path (a `cordin-invoker` machine token). Raw results:
[measurements.jsonl](measurements.jsonl).

The connector called httpbin.org, which echoes request headers back. Its API key was a
throwaway random value; the results record only whether it arrived, never the value.
Everything was deleted at the end through the product's own deletes. An independent
check afterwards found no role under `/cordin/`, no runtime log group, gateway target,
Cedar policy, API key credential provider, connector secret or harness left.

## Setup

- Connector `t10 httpbin`: one revision with `getHeaders` (`GET /headers`) and `getUuid`
  (`GET /uuid`); the key goes in the `X-Cordin-Test` header.
- Agent **caller** may use `getHeaders`; its instructions say to call it once.
- Agent **other** may use `getUuid`; its instructions say to list its tools and call
  none.
- Both were published (no approval required), so each had its own role, harness, endpoint
  and Cedar policy `<harness>_v1`.

## Steps and results

| Step | Result | Time |
|---|---|---|
| Create the connector | secret, `EXTERNAL` credential provider, gateway target `rd9720d9aea` READY | 7.2 s |
| Publish caller, then other | both `live` on `slot_a`, each with its tool policy | 492 s, 531 s |
| Invoke caller | one call to `rd9720d9aea___getHeaders`, success; the key arrived in the header | 15.5 s |
| Invoke other | listed only `rd9720d9aea___getUuid`; no tool call | 9.4 s |
| Caller on `DEFAULT` (how a candidate is tested) | the same tool call, success | 12.1 s |
| `tools/list` signed with the backend's own IAM identity | HTTP 200, **0 tools** | |
| Drift check, then edit other's policy in AWS to add `getHeaders` | before: none; after: one D1 finding, "statement changed" | |
| Restore the policy, check again | no findings | |
| Publish other v2 without tools | harness version has `tools: []` and `allowedTools: []`; the v1 policy stays (v1 is `previous`) | ~8 min |
| Invoke other v2 | no tool events | 7.4 s |
| Delete both agents, then the connector | everything gone (see above) | ~14 min, 2.7 s |

## Findings

**F38. The Cedar principal for an agent is its role's assumed-role ARN, without the
role path.** `AgentCore::IamEntity::"arn:aws:sts::<account>:assumed-role/<role-name>"`
matched calls from a role created under `/cordin/dev/agents/`. Tool listing is filtered
by policy: each agent saw only its own operation, and the backend's IAM user, which has
no policy, got an empty list rather than an error.

**F39. An `EXTERNAL` API key credential provider reads a secret Cordin owns.** The
provider points at `cordin/dev/connectors/<ws>/<connector>` with `jsonKey: api_key`; the
key value never goes to the AgentCore API. The gateway role's grants were enough:
`GetResourceApiKey` on the workload identity, the token vault and
`token-vault/default/apikeycredentialprovider/cordin-dev-*` (written with the
`bedrock-agentcore` service prefix, although the provider ARN AWS returns starts with
`arn:aws:acps:`), plus `GetSecretValue` on the connector secret prefix.

**F40. `Baggage` and `Traceparent` still reach the third-party API on this path.** The
target received `Accept-Encoding`, `Baggage`, `Host`, `Traceparent`, `User-Agent` and
`X-Amzn-Trace-Id`, plus the key header. This confirms R3 F27 for harness → gateway →
OpenAPI target calls: every connector's API learns the account ID and can correlate calls
within a session. Removing it needs a gateway request interceptor, which is Task 10c
(owner's choice 3 b, together with response trimming).

**F41. `DEFAULT` serves the newest harness version with its tools.** A run on `DEFAULT`
called the gateway like a run on the version's slot. This is what the candidate test
route relies on (Task 10 decision 2).

**F42. `tools: []` in `UpdateHarness` removes the gateway.** A version without tools,
built on a harness whose previous version had them, has neither the gateway entry nor
selectors. The shared role keeps `InvokeGateway` (retained versions may need it), and
Cedar denies any tool the policy does not list.

**F43. An out-of-band policy edit is found by the drift check.** The check compares the
SHA-256 of the policy statement with the manifest and reports D1, which blocks the
next publish. Restoring the statement clears it.

**F44. Connector changes are fast; agent builds are not.** Creating a connector (secret,
provider, target) took 7.2 s and deleting it 2.7 s. Publishing an agent with tools took
492 s and 531 s, the same as without tools in Task 9 (F35). Deleting two agents took
about 14 minutes because the cleanup jobs ran one after the other in this script; in the
backend they run on two worker threads.

## Not tested here

- A model naming a tool it was not offered (ADR-0004 open question): Task 10c.
- Revising a connector while a published version uses the old revision: covered by
  offline tests (`tests/db/test_connectors_api.py`), not live.
- A key in the query string: covered offline (`tests/unit/test_agentcore_tools.py`).

## Cost

Five runs of 7–16 s on Nova 2 Lite. At the backend's runtime rate (128 micro-USD a
second, ADR-0008) plus tokens, that is under $0.02; this script did not record each
run's cost. Builds are not billed. The gateway and policy engine cost nothing while idle;
the connector secret ($0.40 a month) existed for 41 minutes.
