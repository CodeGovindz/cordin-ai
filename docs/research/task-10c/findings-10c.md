# Task 10c live findings: response filtering, the kill switch, and revoked grants

Runs 2026-12-21 and 2026-12-23 in us-east-1. Scripts: `backend/spikes/t10c_policies.py`
(shared tool gateway) and `backend/spikes/t10b_consent.py` (per-user GitHub). Both use
the application's own services with DynamoDB Local for Cordin's records. Raw results:
[measurements.jsonl](measurements.jsonl) and
[../task-10b/measurements.jsonl](../task-10b/measurements.jsonl) (entries from
2026-12-23).

## Setup

- `cordin-dev-tool-filter`: the interceptor Lambda (Python 3.12, arm64, 256 MB, 10 s),
  read-only access to the two tool gateways' targets, 7-day logs.
- Both gateways run it on REQUEST and RESPONSE, without request headers
  (`passRequestHeaders: false`). Neither gateway was replaced.
- `t10c_policies.py run`: three connectors and one agent published once:
  - A, httpbin, targets allowlist `baggage`: `getRequestInfo` (declares only `url`),
    `getHeaders` (declares two trace headers);
  - B, httpbin: `getHeaders`, `getUuid`;
  - C, jsonplaceholder: `listComments` (157,745 bytes of JSON, no response schema).

  The agent may call A's two, B's `getHeaders` and C's `listComments`, not `getUuid`.

## Runs

| Run | Outcome |
|---|---|
| 1 | Stopped at the first connector: the gateway refused `text/plain` (F52). The failed target was removed by the teardown. |
| 2 | Published (501 s); every run then failed with `runtime_error`: the gateway returned 500 on connect (F53). The kill switch was refused (F54). |
| 3 | Fixes deployed. Every check ran; the cap probe was inconclusive (the model quoted the first comment). |
| 4 | Every check passed with a precise cap probe and tool-list probes. |
| GitHub | `githubv2` created and pinned; trimming checked; a revoked grant was not recoverable (F57). |

Run 4:

| Check | Result |
|---|---|
| Trimming | `getRequestInfo` returned only `url` |
| 20 KB cap, no schema | the agent saw the "response cut at" line; the last whole comment was 75 of 500 (74 at exactly 20,000 bytes of compact JSON) |
| Baggage, with and without the allowlist | present in both, and both carry the account ID (F55) |
| A tool the version was not given (`getUuid`) | not offered; asked by name, the agent replied NOTOOL and made no call |
| Kill switch on `getRequestInfo` | active after 10.9 s; 7 s later the agent's tool list lacked it and it was not called (F56) |
| Unblock | removed in 0.6 s; the next tool list had it again and the next call succeeded |
| Cleanup | no targets, harnesses, roles, policies, credential providers or connector secrets left |

GitHub (`githubv2`, member A connected from Task 10b): `getAuthenticatedUser` returned
exactly the seven declared fields (`created_at`, `followers`, `following`, `html_url`,
`login`, `name`, `public_repos`) of GitHub's `/user` response.

## Findings

**F52. The gateway accepts only four response media types.** A target whose OpenAPI
responses use any other type fails after creation with "MediaType text/plain is not
supported in response (supported types: application/json, application/xml,
multipart/form-data, application/x-www-form-urlencoded)". Cordin now refuses such
documents at upload with a 422 that names the operation, status and type, before
anything is created in AWS (`domain/connectors.py`, `GATEWAY_RESPONSE_MEDIA_TYPES`).
Referenced responses (`$ref`) are checked too. Connector deletion already removed the
targets of failed revisions, so nothing was orphaned.

**F53. REQUEST interceptor events carry `"gatewayResponse": null`.** The developer
guide says the field is absent on requests. The handler took the key's presence to mean
a response, crashed on every request, and the gateway answered the harness's MCP
connect with 500. Because the filter fails closed, no data leaked, but every tool call
on both gateways failed until the fix: the handler now routes on the field's value.

**F54. Kill-switch policies fail semantic validation as "Overly Restrictive".** With
`FAIL_ON_ANY_FINDINGS`, the policy engine rejects a `forbid` that denies every caller a
tool, which is exactly what a kill switch does. Kill switches are now created with
`IGNORE_ALL_FINDINGS`: schema checks still run, so they must name real tools. Per-version
permits keep `FAIL_ON_ANY_FINDINGS`.

**F55. The interceptor cannot remove the harness's Baggage.** (The setting and header
were removed in Task 10d; both gateways work without them, Task 10d F66.) With `baggage` allowlisted
on a target, the header our REQUEST interceptor sets is merged in front of the
harness's: `cordin=1,Self=…,aws.client.cloud.resource_id=arn:aws:bedrock-agentcore:us-east-1:<account>:runtime/…`.
Without the allowlist the harness's Baggage arrives unchanged. Either way the AWS
account ID and runtime ARN reach every shared connector's API. Accepted and documented
(owner's choice 3 a). The allowlist setting (`ToolsConfig.neutral_baggage`) and the
interceptor's header add nothing and can be removed.

**F56. A blocked tool disappears from the agent's tool list.** The engine filters
`tools/list` by Cedar (as R3 F22 found for membership), so after a block the agent no
longer sees the tool and cannot ask for it. A direct call while blocked was not
captured; `forbid` wins over every `permit` by Cedar's semantics.

**F57. A grant revoked on GitHub is not recoverable.** After the member revoked
`Cordin AI (dev)` on GitHub:

- each call failed with "An internal error occurred. Please retry later." (three
  attempts), and no `consent_required` event was returned;
- the Consent Portal still listed GitHub and both targets as Connected, with no action
  to disconnect.

AgentCore keeps the revoked token in its vault (GitHub OAuth tokens do not expire) and
asks for consent only when it holds none. The documented way to clear it is
`forceAuthentication: true` in the tool call's `_meta`. The revoked token cannot reach
GitHub, so this locks the member out of GitHub tools rather than exposing anything.
**Resolved in Task 10c2** (ADR-0004d): members ask to reconnect, and the interceptor adds
`forceAuthentication` to their next call. The revoked token in this run later left the
vault on its own, cause unknown (Task 10c2 F61).

## Timings and cost

Publishing took 501–504 s per run; agent runs took 7–17 s. Deleting an agent took about
7 minutes. Four spike runs, the GitHub part and their model calls cost under $0.10. The
filter Lambda costs nothing idle.

## Not tested here

- `scripts/block_catalog_operation.py` against the per-user gateway. It uses the same
  `put_block` as the workspace kill switch, so F54's fix applies to it; it was only
  tested offline.
- A direct call to a blocked tool (see F56).
- The member-side recovery from F57 (done in Task 10c2).
