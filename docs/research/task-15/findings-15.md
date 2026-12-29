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

# Task 15b findings: hosting on Lambda behind API Gateway

Run 2026-12-29 in us-east-1 with `backend/spikes/t15b_hosting.py run` and `limits`. A
temporary FastAPI app behind Cordin's own middleware ran on Lambda (arm64, 1024 MB) with the
Lambda Web Adapter 1.1.0, behind a temporary regional REST API with response streaming. It
was deleted afterwards. Raw results: [measurements.jsonl](measurements.jsonl).

## Findings

**F122. The backend fits in a zip, without Docker.** 95.8 MB unzipped, 39.4 MB zipped. The
`cordin` package has to be installed into it, not copied: `cordin/__init__.py` reads its
version from the package metadata, and the copy answered 502.

**F123. A cold start takes about 6 seconds.** The first request took 6.4 s; Lambda's init
took 3.7 to 4.7 s, and importing the app 4.2 s. The most memory used was 188 MB.

**F124. What passes through unchanged.** Stream events arrived as they were sent (0.8 s,
2.8 s, up to 10.8 s). A 303 with two `Set-Cookie` headers, a 204, the `Authorization`,
CSRF and `Cookie` headers, repeated query values, non-English text, the security headers
and a 4 MiB upload were intact.

**F125. A caller who leaves does not stop the function.** The client closed after 3 of 30
events; the function sent all 30 and recorded "completed". A hosted run cannot be cancelled
by closing the connection.

**F126. A silent stream is lost.** With 330 s between two events, the client received the
first one, then nothing for its whole 960 s wait, and the connection was not closed. The
function had sent both. With a comment every 30 s, both arrived.

**F127. An oversized body answered 502, not 413.** The app refused from `Content-Length`
and closed while the adapter was still writing the body (`hyper::Error(BodyWrite,
ConnectionReset)` in the log). The guard now reads and discards the body, up to 10 MiB,
before it answers. After the change, 4 MiB + 1 byte got the app's 413. Bodies of 5 and
11 MiB got 413 without reaching the function.

**F128. The stage throttle works.** At 1 request a second with a burst of 2, 40 requests
sent by 8 threads got 14 answers and 26 429s.

### Sign-up by invitation

Run 2026-12-29 with `backend/spikes/t15b_invite.py run`: a temporary user pool set up like
the dev pool, a pre sign-up trigger, the real Google client, and one browser sign-in by the
owner. The dev pool was not touched.

**F129. The trigger can hold sign-up to an invite list, Google included.**

| Sign-up | Trigger source | Email it is judged by | Result |
|---|---|---|---|
| Password, not invited | `PreSignUp_SignUp` | `email` | Refused |
| Password, not invited, naming an invited `custom:google_email` | `PreSignUp_SignUp` | `email` | Refused |
| Password, invited, no `email` attribute sent | `PreSignUp_SignUp` | `email`, set by Cognito | Accepted |
| Google, not invited | `PreSignUp_ExternalProvider` | `custom:google_email` | Refused, no user left |
| Google, invited | `PreSignUp_ExternalProvider` | `custom:google_email` | Accepted |
| Created by the administrator | `PreSignUp_AdminCreateUser` | none needed | Accepted |

A Google sign-up carries no `email` attribute, so the trigger must pick the attribute by
source. A refusal reaches the callback as `error=invalid_request` with "PreSignUp failed
with error <message>".

**F130. Taking an email off the list does not shut anyone out.** A Google user who had
signed up signed in again with the invitation withdrawn, and the trigger did not run.
Removing access means disabling the user.

### The hosted backend

Deployed 2026-12-29 at `https://api.cordin.tech` and run with
`backend/spikes/t15b_live.py run`, which writes a throwaway user's session into the table
and then uses only HTTPS. It deleted what it made.

**F131. A new custom domain answers 403 for a few minutes.** The domain reported
`AVAILABLE` while `/health` answered `403 Forbidden`; a few minutes later it answered 200.

**F132. The first request after idle takes about 6 s.** The API function's init took 5.4 s
(limit 10 s) and it used at most 315 MB of 1024 MB. The worker's init took 3.4 s.

**F133. The product works hosted.** Publishing through the queue and worker took 247 to 260 s
(243 to 303 s in the earlier local runs, F119). Answers in one reply and as a stream, a
75 s silent stretch with keep-alive comments, a conversation, API, web and knowledge
connectors with uploads and tools, a 413 for an oversized upload, the drift and daily
checks, and deletion (harnesses gone in about 200 s) all worked.

**F134. A test case run by the worker could not be scored.** It left no spans at all. In a
Lambda function botocore adds the invocation's trace header to each AWS call, and without
tracing it says `Sampled=0`, which AgentCore obeys. `backend/spikes/t15b_trace.py` ran one
temporary harness three ways: 5 spans without the header, 0 with it, 5 through the
backend's client, which now drops it. Runs started by the API were recorded either way.
After the fix the hosted test case scored 1.0.

**F135. The account's concurrency limit shows as 500s.** A burst of 120 requests got 40
answers, 47 429s and 33 500s; the function was throttled 33 times in the same minutes. A
second burst got 5 500s. The account runs 10 functions at once (an increase to 1,000 is
with AWS), and a streaming run holds one until it ends.

Later the same day AWS raised the limit to 1,000. The same burst got 97 answers, 23 429s
and no 500.

**F136. Browser sign-in works.** The owner signed in with Google at the hosted address with
an account made before the invite check. The trigger did not run.

## Not tested hosted

- The GitHub (per-user) agent.
- A new sign-up on the dev pool: the trigger refused a test event there, and F129 covers
  sign-ups.
- The sweep picking up a job that was lost, and the alarms firing.
