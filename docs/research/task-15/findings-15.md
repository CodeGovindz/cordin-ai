# Task 15 findings: closing the cross-workspace token gap (F64)

Run 2026-12-28 in us-east-1. Script: `backend/spikes/t15_auth.py run`. Raw results:
[measurements.jsonl](measurements.jsonl). It used a temporary user pool (Essentials, with a
pre token generation trigger, V2_0) and two temporary harnesses, and deleted them. The dev
pool was not touched. Sign-in was the authorization code flow, then refreshes, on a client
set up like the backend's (secret, refresh token rotation, the gateway scope).

## Findings

**F115. Only the refresh API can ask for a claim.** The trigger adds `cordin_workspace`
from the caller's client metadata.

| Refresh | Claim in the access token |
|---|---|
| `/oauth2/token` with `aws_client_metadata` (what the backend uses today would need) | None |
| `GetTokensFromRefreshToken` with `ClientMetadata` | The workspace asked for |
| `/oauth2/token` without metadata | None |

With `GetTokensFromRefreshToken` the scopes stayed the same (including
`cordin-gateway/invoke`), the refresh token rotated, and it took 1.6 s.

**F116. A harness can require the claim.** With `customClaims` (`cordin_workspace` equals
`ws-a`), the token with `ws-a` was answered. The token with `ws-b` and the token without the
claim were refused, with `500 Internal Server Error` and not 401 or 403.

**F117. A harness without a JWT authorizer accepts only AWS sign-in.** It ran and stopped
with SigV4 and refused a valid bearer token (`AccessDeniedException`). The harness with a
JWT authorizer refused a SigV4 call.

## The backend under its own role

Run 2026-12-28 with `backend/spikes/t15_product.py run` and `score`: the app runs as
`cordin-dev-backend`, so any call the role lacks fails.

**F118. What the first role missed.** Written from the code and CloudTrail, it was short of:

| Call refused | Why, and the grant |
|---|---|
| `TagResource` on API key providers, harnesses, runtimes, workload identities | AWS tags what it creates and checks the caller |
| `iam:GetRole` on a role that does not exist yet | It has no path to match; granted by name prefix |
| `CreateHarness`, `CreateAgentRuntime`, `CreateAgentRuntimeEndpoint` | Checked against the literal `harness/*` or `runtime/*`; granted with `${*}`, which matches only that, and Cordin's tags required |
| `CreatePolicy`: "Insufficient permissions to call gateway" | The kill switch's policy is validated by resolving its tool on the gateway, which needs `InvokeGateway`. Cedar permits the backend no tool |
| `Evaluate` on `evaluator/Builtin.GoalSuccessRate` | Checked under the account and region, not the account-less ARN that responses show |

**F119. The role then ran everything the backend does:** every kind of connector, document
upload and search, publishing with tools and a test case, all four tool kinds, a
conversation, memory and its deletion, drift check, a second publish, the per-user harness,
scoring, and deletion. It was refused `UpdateHarness`, the command API, creating a role
without the boundary or outside the agent path, and `iam:ListUsers`.

**F120. A failed build left its role and tool policy behind for good.** The harness record,
which deleting an agent reads, was written only after a successful build. The failed runs
left 12 roles and 6 policies. The record is now written before AWS is touched.

## Per-user tools with the claim

Run 2026-12-28 with `backend/spikes/t15_member.py run`, after a real browser sign-in.

**F121. The claim works end to end.** The member's token, refreshed for the workspace, was
accepted by the harness, and the per-user gateway exchanged it: the GitHub tool succeeded
without a new consent. The same harness refused the token issued for another workspace and
the sign-in token without a claim (500), and answered the right one.

## Not tested here

- A Google account that is not linked to a password account. The sign-in in F121 used
  "Continue with Google" (the owner's report) on a linked account.
- The trigger's own log (the read returned no events; the claims in the tokens are the
  evidence that it ran).
