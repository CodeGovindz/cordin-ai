# Task 10d findings: security audit and the acceptance gates

Run 2026-12-24 in us-east-1. Live script: `backend/spikes/t10d_security.py`, using the
application's own services (Task 10b's `App`) and DynamoDB Local; members A and B signed
in through the real BFF login. Raw results: [measurements.jsonl](measurements.jsonl).
The threat model is [docs/security/threat-model.md](../../security/threat-model.md).

The audit had four parts:

1. a live rerun of R2a's bypass matrix against a harness the product built;
2. an independent code review (read-only, fresh context), whose findings were checked in
   the code before acting on them;
3. dependency scans of the three lockfiles;
4. the fixes, each with a test.

## Live: gate 2 on a product-built harness

Setup: GitHub on, an httpbin connector on the shared gateway, and an agent with both
tools, published through `PublishingService` in 484 s (`slot_a`, both gateways, a tool
policy). Everything was deleted afterwards through the product (no harness, role, target
or connector secret left).

| Check | Expected | Result |
|---|---|---|
| A runs the agent: GitHub `getAuthenticatedUser` (per-user gateway) | works | A's login |
| A runs the agent: httpbin `getHeaders` (shared gateway) | works | works; Baggage present, no `cordin=1` (F66) |
| A's access token, new session, straight to the harness | allowed (control) | allowed |
| A's token with a broken signature | refused | refused (500, as R2a F4) |
| An unsigned token naming A | refused | refused (500) |
| No token | refused | 403 `Missing Authentication Token` |
| SigV4 as the backend's IAM user | refused | 403 `requires OAuth Bearer token authentication` |
| The invoker's machine token, new session | allowed (control) | refused: the harness could not load the per-user gateway (F65) |
| B's token on A's session | refused | 403 (session pinning) |
| Command API: B's token on A's session | refused | 403 |
| Command API: SigV4 as the backend's IAM user | refused | 403, explicit deny in `cordin-dev-backend-denies` (F63) |
| Command API: A's own token on A's session | runs (R2a F3) | ran `echo`, exit 0 |
| A's BFF token straight to the per-user gateway | 403 | 403 |
| An API key run of this agent | 409 | `user_tools_need_a_member` |

## Findings

**F62. The product's harnesses hold R2a's results.** Every bypass that R2a refused on a
hand-made harness is refused on one the builder made with the product's settings:
broken and unsigned tokens, no token, SigV4, another member's token on a session (invoke
and commands). Session IDs are server-made and the session was stopped afterwards.

**F63. The backend's own identity can no longer use the command APIs.**
`cordin-dev-backend` (new stack) attaches `cordin-dev-backend-denies` to the IAM user the
backend runs as until Task 15: an explicit deny of `InvokeAgentRuntimeCommand` and
`InvokeAgentRuntimeCommandShell` on every resource. The policy simulator shows
`explicitDeny` for both and `allowed` for `InvokeHarness`, `InvokeAgentRuntime` and
`CreateHarness`, and the live call names the policy in its error. JWT harnesses refuse
SigV4 anyway; the deny covers a harness ever switched to IAM sign-in, and stops code
paths, not someone who can edit IAM.

**F64. Every harness accepts every member's token, from any workspace.** The harness
authorizer checks only `allowedClients` (the BFF and invoker clients), so a token is
tied to the user pool, not to a workspace or an agent (R2a experiment 4, and the code in
`domain/compiler.py`). Workspace isolation at the harness therefore rests on members
never holding a token (R2a F3), which the BFF guarantees and
`test_sign_in_creates_a_session_and_no_token_reaches_the_browser` tests. Recorded as the
largest remaining risk; binding tokens to a workspace is design work for Task 15.

**F65. A machine token cannot run an agent that has per-user tools, even directly.**
Invoked with the invoker's client-credentials token, the harness itself failed with
`runtimeClientError` ("Failed to load tool 'user'"): the token exchange needs a member.
This matches Cordin's own 409 for API key runs of such agents; plain agents still accept
machine tokens (Task 8 L2).

**F66. Without the interceptor's `baggage` header both gateways still work.** The tool
filter now returns only the request body. GitHub answered on the per-user gateway and
httpbin on the shared one; httpbin saw the harness's own Baggage, with the account ID,
as Task 10c F55 found, and no `cordin=1`.

**F67. The exchange client's machine tokens reached the per-user gateway; they no
longer do.** The exchange client must allow client credentials (R2b F10), and agent
roles may read its secret. Before the change, a client-credentials token from it (no
`username`, `sub` = the client ID) listed all four GitHub tools; a call returned 200
with no result, so no member's GitHub was reached, but Cedar let it through. The Cedar
permit now also requires `principal.hasTag("username")`, a claim exchanged tokens carry
(measured: `acr, amr, auth_time, client_id, exp, iat, iss, jti, origin_jti, scope, sub,
token_use, username, version`). After the change the machine token lists no tools, and
the exchanged token lists four and gets A's profile, trimmed to seven fields.
**The policy update took effect late:** 80 s after `UpdatePolicy` a valid exchanged token
was refused (403, -32002); 223 s after, it worked. Changes to this policy can briefly
refuse valid calls.

**F68. Code review: no high-severity issue; medium and low ones fixed.** The review
(read-only, fresh context) was checked against the code before acting:

| Issue | Fix | Test |
|---|---|---|
| No request size limit; bodies parsed before sign-in is checked | `HttpGuardMiddleware`: over 256 KB is 413 before the app reads it, streamed bodies counted | `tests/unit/test_http_guard.py` |
| No HTTP security headers | CSP `default-src 'none'; frame-ancestors 'none'`, nosniff, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, HSTS, `Cache-Control: no-store` on every response, including 500s | same |
| Deployment and drift responses carried harness, role and gateway ARNs (the account ID) | `ManifestView` without ARNs; drift findings name resources (`arn_name`) | `test_deployments_never_show_aws_arns_or_the_account`, `test_role_and_gateway_drift_name_resources_without_arns` |
| An elicitation whose link did not match kept its text in the tool preview | every elicitation's text is replaced; only AgentCore's link raises `consent_required` | `test_an_elicitation_without_a_valid_link_raises_no_event_and_hides_its_text` |
| Interceptor `$ref` expansion had no work limit | 5,000-node budget per operation; over it, results are withheld (GitHub uses 9–16) | `test_a_schema_that_fans_out_is_cut_off_and_its_results_withheld` |
| Trimming passed a value of another type whole; non-text blocks and error messages uncapped | wrong-type scalars dropped, arrays trimmed item by item; non-text blocks withheld; error messages capped, code and data kept | `test_a_value_of_another_type_than_declared_is_not_passed_whole` and two more |
| SSRF check: NAT64 counts as global, numeric host forms, path characters | NAT64, 6to4 and Teredo checked by their embedded IPv4; labels must be host-name labels and the last must start with a letter; RFC 3986 path characters only | `tests/unit/test_connector_schema.py` |
| Hidden-route check searched source lines | walks the app's routes and compares them with OpenAPI | `test_no_hidden_v1_routes` |
| Exchange client tokens without a member passed Cedar | F67 | `test_cedar_permits_tool_calls_only_with_exchanged_tokens` |

Recorded, not changed:

- **Harness tokens are not tied to a workspace (F64).** Task 15.
- **A model can repeat a link in its own text.** Run links cannot complete (Task 10c2
  F58), and model text is streamed token by token.
- **DNS can change after the connector check.** The gateway calls from AWS's network
  (ADR-0004a).
- **A GET with no workspace header can create the user's default workspace.** This
  happens only when the user is in no workspace (`ensure_default`, `api/security.py`), so
  a GET recreates at most the user's own default.
- **Signing in again leaves the earlier session.** It still ends on its own idle and
  absolute expiry.
- **Agent roles may describe every log group in the region (`log-group:*`).** That shows
  log group names, not their contents. A narrower resource can be tried in Task 15.

**F69. Dependencies have no known vulnerabilities.** `pip-audit` 2.10.1 on both uv
lockfiles and `npm audit` on infra found none. Both now run in CI and fail it on any
finding.

## Acceptance gates after Task 10d

| Gate | Status | Evidence |
|---|---|---|
| 1 Identity: users access only their own delegated credentials | Met | R2b; Task 10b (each member's own GitHub token); F67 (tokens without a member reach no tools) |
| 2 Security: direct harness access, cross-tenant access, session replay and both command APIs are blocked | **Met**, with F64 as the remaining risk | F62, F63; `test_cross_tenant.py` (every `/v1` route); server-made session IDs and stops (ADR-0008); no token reaches a client |
| 3 Deployment: v2 failure, v1 restore, measured recovery | Met | Task 9: 11.6 s |
| 4 Governance: published versions stay stable despite connector, schema and policy edits; drift is detected | Met | Immutable targets and pins (ADR-0005, Task 10); a live out-of-band policy edit found by drift (F43); schema and target drift tests; kill switches leave versions unchanged (Task 10c) |
| 5 Consent: the initiating and consenting user are verified identical | Met | Only the portal's own Connect completes a consent (Task 10c2 F58) |

## Timings and cost

Publishing took 484 s and the teardown about 9 minutes. Probe runs and the two claims
checks cost under $0.05. The new stack costs nothing.

## Not tested here

- A token from a different Cognito pool and an expired token, on the product's harness:
  R2a covered both; the authorizer settings are the same (`discoveryUrl`, `allowedClients`).
- The Lambda's behaviour when the gateway times it out (does the gateway fail the call
  or pass the result?). The node budget keeps the function well inside its 10 s.
