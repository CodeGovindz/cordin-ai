# Task 9 live findings: publishing to AgentCore, and acceptance gate 3

Run 2026-12-17 in us-east-1. Script: `backend/spikes/t9_publish.py run`, which uses the
application's own `PublishingService`, `AgentCoreBuilder`, `RunService` and
`HarnessRunner`, with DynamoDB Local for Cordin's records. Invokes used the API key path
(a `cordin-invoker` machine token). Raw results: [measurements.jsonl](measurements.jsonl).
The agent was deleted at the end through the product's own delete, and a check found no
harness, role or log group left.

## Steps and results

| Step | Result | Time |
|---|---|---|
| Publish v1 ("reply ALPHA") | `live` on `slot_a`, harness version 1, model lifecycle ACTIVE, request hash recorded | 562 s (role, harness build, endpoint build) |
| Invoke | "ALPHA", version 1 | 9.0 s, 981 micro-USD |
| Publish v2, a bad version ("reply BROKEN") | `live` on `slot_b`, harness version 2 | 483 s (update, endpoint build) |
| Invoke | "BROKEN", version 2 | 7.2 s |
| Roll back | pointer flip in **0.02 s** | |
| Invoke | "ALPHA", version 1, from `slot_a` | **11.6 s** after the rollback started |
| Read back from AWS | `allowedTools` `[]` on both versions; endpoints DEFAULT→2, slot_a→1, slot_b→2; role under `/cordin/dev/agents/` with the permissions boundary; 3 log groups, all 7-day retention | |
| Delete the agent | harness, endpoints, role and log groups gone | 463 s |

## Acceptance gate 3: "v2 failure → v1 restore with measured recovery time"

**Recovery time: 11.6 seconds from the rollback request to v1's answer.** The pointer
flip itself took 0.02 s; the rest was the first run on `slot_a` after eight idle
minutes (a session start, then the model call). No build is involved, because `previous`
stays built on its own slot (ADR-0002, ADR-0009).

## Findings

**F34. A new role can be rejected by CreateHarness itself.** The first live attempt
failed in 3 s: `CreateHarness` returned `ValidationException: Role validation failed`
for a role created a second earlier. In R3 the same cause showed up later, as a
`CREATE_FAILED` harness. Both are IAM eventual consistency. The builder now retries both
forms with waits of 15, 30, 45 and 60 s (5 attempts), and only for that message; other
validation errors end the build at once (unit tests pin both). The failed attempt left
only the role, which `teardown` deleted.

**F35. Builds take about 8 minutes per publish.** A first publish is a harness build plus
an endpoint build (562 s, including the role retry); later publishes are an update plus
an endpoint build (483 s). With approval required, the endpoint build (about 4 minutes)
happens after approval.

**F36. Deleting an agent takes about 8 minutes in AWS.** Endpoints, then the harness,
then the role and log groups. In the product this runs as a background CLEANUP job; the
agent's records are gone at once.

**F37. Log groups exist only per endpoint that ran or was built.** Three groups for
DEFAULT, slot_a and slot_b, all set to 7 days by the builder after each build and
promotion. A group created later by a first run on an endpoint would keep AWS's default
(never expire) until the next build sets it. Task 15 closes this with a retention check.

## Cost

Five invokes and four builds. Builds are not billed as runtime; invokes cost about
$0.001 each under the estimate. Cost Explorer confirmation is pending (it lags a day).

## One harness per deployment (2026-12-26)

Script: `backend/spikes/t9b_publish.py run`, after the change in ADR-0009's amendment.

| Step | Result | Time |
|---|---|---|
| Publish v1 | `live` | 241.5 s |
| Publish v2 with approval required | `awaiting_approval`, with its own harness | 235.3 s |
| Try the candidate; invoke the live agent meanwhile | "VERSION-2"; "VERSION-1" | |
| Approve v2 | `live` | **1.6 s** |
| Drift check | no findings | |
| Roll back | pointer flip in 0.03 s, then "VERSION-1" | 5.9 s for the answer |
| Publish v3 | `live`; v2's harness `DELETING`, v1's and v3's kept | 236.3 s |
| `UpdateHarness` on the live harness from outside Cordin | finding "harness: version 1, found version 2", not blocking | |
| Log groups | 3, all 7-day retention | |
| Delete the agent | no harness, role or log group left | 224 s |

**F87. Publishing takes about 4 minutes instead of 8.** AWS builds a harness once, for
its `DEFAULT` endpoint. A named endpoint is a second full build, even of a version
`DEFAULT` already serves ([AWS: build time on platform version V2][v2]), and Cordin no
longer creates one. A harness cannot be set to platform version V1 in the API.

**F88. Going live costs no build.** After approval the pointer flipped in 1.6 s, against
about 4 minutes for the endpoint build before (F35).

**F89. Deleting an agent takes under 4 minutes,** down from about 8 (F36): there are no
endpoints to delete first.

**F90. The backend's identity can no longer update a harness.** `cordin-dev-backend-denies`
now denies `UpdateHarness` and `UpdateAgentRuntime`. IAM's policy simulator showed both as
`explicitDeny`, with harness create, delete and invoke still `allowed`, and a real
`UpdateHarness` call returned `AccessDeniedException`. CloudTrail from the run above shows
that AgentCore calls `UpdateAgentRuntime` with the caller's permissions when a harness is
updated, and not when one is created or deleted. No publish was run after the deny.

[v2]: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-versioning.html
