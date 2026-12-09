# R2a findings: JWT-inbound harness, session pinning, bypass attempts

Run 2026-12-08 against `cordin_r2_jwt` (Nova 2 Lite, Cognito pool `cordin-r2`).
Raw results: [measurements.jsonl](measurements.jsonl). Script: `backend/spikes/r2_identity.py`.

## Results

| # | Experiment | Expected | Result |
|---|---|---|---|
| 1 | User A, access token from the backend's app client | allowed | allowed |
| 2 | User A continues the same session | allowed | allowed |
| 3 | User B sends A's session ID (session pinning) | rejected | **rejected**, 403 `AccessDeniedException` |
| 4 | User B in a new session | allowed | allowed |
| 5 | A's token issued to a *different* app client (`allowedClients`) | rejected | rejected |
| 6 | Token from another Cognito pool (issuer) | rejected | rejected |
| 7 | ID token instead of access token | rejected | rejected |
| 8 | Tampered signature | rejected | rejected |
| 9 | Expired access token (waited 5.5 min) | rejected | rejected |
| 10 | SigV4 call from an admin IAM user | rejected | rejected, 403 "This harness requires OAuth Bearer token authentication." |
| 11 | **A's token runs a shell command in A's own session** (`InvokeAgentRuntimeCommand`) | rejected | **allowed**: `echo` ran as `root`, exit 0 |
| 12 | B's token runs a command in A's session | rejected | rejected (session pinning) |
| 13 | IAM policy simulator: backend policy | commands/admin denied | `InvokeAgentRuntimeCommand`, `...CommandShell`, `UpdateHarness`, `UpdateHarnessEndpoint` explicitDeny; invoke allowed |

## Findings

**F1. Session pinning works on harness runtimes** (unvalidated assumption → validated).
Another user's token is rejected on both invoke and command calls for a session it did not
create. Our own session-ownership record stays as the second layer, as planned.

**F2. `allowedClients` and issuer checks work.** Cognito access tokens carry `client_id`
and no `aud`, so `allowedClients` (not `allowedAudience`) is the right control for Cognito.
ID tokens (which have `aud`, not `client_id`) are rejected.

**F3. Any holder of a harness-accepted token can run root shell commands in their own
session, and reach the execution role's credentials.** IAM policies do not apply to
bearer-token calls, and `allowedTools` does not govern the command API (AWS documents
this). From inside a command:
- No credentials are in environment variables (only `AWS_REGION`, `AWS_DEFAULT_REGION`,
  `AWS_DNS_SUFFIX`, `AWS_EXECUTION_ENV`, `AWS_GENAI_CONTENT_EXTRACTION_OPT_OUT`).
- The microVM metadata service issues a session token, and
  `/latest/meta-data/iam/security-credentials/` returns 200 listing one role.
  We did not fetch the credential document; AWS's credentials-management page states that
  any code in the VM can obtain the execution role's credentials this way.

Consequences (design, not patches):
1. **Users must never hold a token the harness accepts.** The Backend-for-Frontend design
   moves from "good practice" to a hard security requirement: a leaked user token is root
   in that user's session plus the agent's execution-role credentials.
2. **The backend exposes no path to the command or shell APIs.** A test in Task 8 asserts
   the API has no such route and the runner never calls them.
3. **Execution roles are per agent and least-privilege.** The role's credentials are
   reachable from any session of that agent (also by a prompt-injected agent that has a
   shell tool), so the role may only do what every user of that agent may do: invoke its
   pinned models, write its logs, call its Gateway. No table, bucket or cross-tenant access.
4. **Prefer a JWT-inbound Gateway with per-user OAuth (R2b).** If the harness reached tools
   through an IAM-authenticated Gateway, leaked execution-role credentials could call those
   tools directly. With a JWT Gateway and per-user tokens, role credentials alone cannot.

**F4. Rejected bearer tokens come back as HTTP 500, not 401.** The raw response
(`spikes/r2_raw_reject.py`) is status 500 with `x-amzn-errortype: UnrecognizedClientException`
and `WWW-Authenticate: Bearer`. botocore reports it as `500 Internal Server Error`, and
botocore's standard retry mode retries 500s. The HarnessRunner (Task 8) must classify by
`x-amzn-errortype`, treat it as an authentication failure, refresh or re-login, and never
retry it as a server error.

**F5. Cognito access token claims** (admin auth flow): `client_id`, `sub`, `iss`,
`token_use=access`, `scope=aws.cognito.signin.user.admin`, `exp`, `iat`, `jti`,
`origin_jti`, `event_id`, `auth_time`, `username`, `acr`, `amr`. The
`aws.cognito.signin.user.admin` scope lets the bearer call Cognito user APIs (for example,
change their own attributes). The backend-held token is the only one, so this stays inside
the backend.

**F6. "Same `sub`, different issuer" cannot be tested with Cognito** (Cognito generates
`sub`), and it is moot: the harness accepts exactly one discovery URL, so a token from any
other issuer is rejected before session pinning is consulted (experiment 6).

**F7. Browser login through the backend works** (`spikes/r2_bff_login.py`, owner signed in
on 2026-12-08). Authorization code + PKCE (S256) with a confidential client; the login
`state` is bound to a short-lived HttpOnly cookie against login CSRF; the code exchange
uses HTTP Basic client authentication. The browser held only the opaque `cordin_session`
cookie; the harness answered using the server-held access token (scope
`openid profile email`). After sign-out the session no longer existed. Not yet verified:
the result of the refresh-token revocation call (the spike does not check it). Task 5 adds
a test that a revoked session's tokens are rejected.

## Still open in R2

- R2b: Consent Portal + JWT Gateway + per-user GitHub token; identity propagation from the
  harness to the Gateway.
- R2c: Google federation and account linking.
- R2d: ADR-0003.
