# Architecture (v1, frozen 2026-12-01)

Cordin AI is a multi-tenant, API-first platform for building, testing, evaluating,
approving, publishing and rolling back AI agents that use governed tools with per-user
delegated credentials. Agents run on Amazon Bedrock AgentCore Harness (powered by
Strands Agents). Users never see that stack; the public API speaks only in product terms.

The full task plan is in [plan.md](plan.md). Decisions are recorded in [adr/](adr/).

```mermaid
flowchart TB
    C["Client (curl now, UI later)"] -->|"opaque session token"| BFF
    subgraph BFF["Cordin backend (FastAPI)"]
        API["API: agents, versions, publish, chat, connectors, usage"]
        VAL["Strict request schemas (extra=forbid, no override fields)"]
        CMP["Compiler: AgentSpec + pinned revisions -> Harness config"]
        RUN["Runner: LocalStrands | Harness"]
        OWN["Session ownership + deployment manifests"]
    end
    COG["Cognito (federated IdPs)"] <-->|"auth code + PKCE, confidential client"| BFF
    BFF -->|"SigV4, or the member's token for per-user tools"| H["Harness per deployment, called on DEFAULT; pointer: live / previous / candidate"]
    H --> HOOK["before_tool_call Lambda: rules named by the hook -> allow/deny (ADR-0011)"]
    HOOK --> OWN
    H -->|"user identity via Cognito token exchange (R2b)"| GW["Gateway (JWT inbound) + Cedar"]
    GW --> AID["AgentCore Identity token vault"]
    CP["Consent Portal"] --> AID
    GW --> EXT["Slack / GitHub / Jira / custom MCP"]
    GW --> WEB["web fetch Lambda: listed https hosts only (ADR-0012)"]
    GW --> KB["one Managed Knowledge Base per knowledge connector (ADR-0013)"]
    BFF --> DDB["DynamoDB single table"]
    BFF --> MEM["AgentCore Memory: facts per member and agent (ADR-0014)"]
    BFF --> EVAL["AgentCore Evaluations: quality scores of test cases (ADR-0015)"]
```

## Key design points

1. We own the agent format (`AgentSpec`). AgentCore config is generated at publish time
   by a pure compiler, so AgentCore is a replaceable backend.
2. A `Runner` interface with `LocalStrandsRunner` (dev and tests) and `HarnessRunner`,
   both emitting normalized `RunEvent`s. Contract tests run identical cases on both.
3. Only the backend calls AgentCore. Public API schemas have no override fields.
4. Publishing is asynchronous and tolerates ~4-minute harness builds.
5. Rollback uses pre-built endpoints plus an atomic routing pointer (DynamoDB conditional
   write with a generation number). External side effects are never rolled back.
6. Every run is budget-checked first, metered from usage events, and linked to its
   deployment manifest. Tokens, secrets and sensitive payloads are never logged.
7. `ModelRef` uses our provider names (`bedrock|openai|gemini|litellm`) with typed
   inference parameters. Capabilities live in a registry backed by R1 test results.
8. `AgentVersion` pins config, prompt hash, model, connector and policy revisions, tool
   schema hashes, skills hash, harness version and secret *references*. The knowledge base
   is a declared mutable dependency.

## Decision register

| Decision | Evidence level | Resolved by |
|---|---|---|
| Backend stack (ADR-0001) | Validated | Task 1 tests |
| Harness JWT inbound with `allowedClients`; versions and endpoints; lifecycle hooks; session-binding API; OBO needs an inbound IdP token | Documented | R1, R2 |
| Identity, sessions and delegated tool access: Cognito + BFF, JWT harness, token exchange to Gateway, Consent Portal, explicit linking (ADR-0003) | Accepted design, each hop proven in spikes (R2a�R2c) | Task 5, Task 8 acceptance tests |
| SigV4 with a user-ID header rejected (ADR-0003a); Microsoft on-behalf-of deferred (ADR-0003b) | Documented | Desk review |
| Infrastructure as code: CDK (Python) in `infra/`, cdk-nag in CI, deploys only by the owner after `cdk diff` | Validated (`infra/tests/`, `cordin-dev-auth` deployed) | Task 5a |
| BFF client has no usable sign-in API flow (only inert `ALLOW_CUSTOM_AUTH`; empty means Cognito defaults) | Validated (live probe, Task 5a runbook) | Task 5a |
| BFF sessions: hashed cookie key in DynamoDB, PKCE + state cookie + nonce, verified tokens, idle 8 h / absolute 7 d, CSRF header on writes, refresh with rotation and version-checked save, revoke on sign-out | Validated offline (`tests/db/test_auth_flow.py`) and live: real sign-up and sign-in; rotation returns a new refresh token; the old one fails after the 30 s grace; revocation ends the refresh token and its access token (closes R2a F7). `REFRESH_TOKEN_AUTH` refusal inconclusive, re-run pending | Task 5b (`docs/research/task-05/findings-5b.md`) |
| Harness JWT authorizer honours Cognito revocation (or only signature and expiry) | **Validated: it does not** (Task 8 F31); acceptable because users never hold harness tokens and the BFF checks the session first | Task 8 |
| Workspaces as tenants; memberships keyed by Cognito sub; roles owner/builder/viewer checked per route; last-owner and member-limit rules in DynamoDB transactions | Validated offline (`tests/db/test_workspace_repository.py`, `test_workspaces_api.py`) | Task 5d |
| Cross-tenant suite over every `/v1` route, coverage enforced from OpenAPI | Validated (`tests/db/test_cross_tenant.py`; fails when the membership check is removed) | Task 5d |
| Invites accepted only with a Cognito-verified email; Google-only accounts cannot accept yet | Accepted design; open whether to map Google's `email_verified` | Task 5d runbook |
| Gateway + Cedar for external tools; `before_tool_call` hook for built-in tools | Gateway + Cedar **Validated** (Task 10, 10b, 10c); the hook **Validated** (Task 11 F70–F75: versioned with each harness version, rules named by their SHA-256, deny on failure) | Task 11 |
| Built-in tools: `todo_write`, `retrieve_context`, AWS's Code Interpreter (no internet, no role); never shell, files, subagent, Browser; never the harness's `web_fetch` (ADR-0012); Code Interpreter charged 13,064 micro-USD a call (ADR-0011) | **Validated** (offline; live product test: Code Interpreter under the narrow grant, hook allowed, drift clean) | Task 11 |
| One shared Gateway and Consent Portal; workspace enablement compiled into exact `allowedTools` selectors; Cedar ENFORCE with member-sub policies for workspace-owned targets (ADR-0004) | **Validated** (R3 F22, F23: non-members denied and filtered from `tools/list`; removal applies in ~10–15 s) | R3 spike; Task 10 |
| Teams' files are searched by knowledge connectors: one Managed Knowledge Base each, files sent inline, results rewritten by the tool filter, each search charged (ADR-0013) | **Validated** (offline; live product test, Task 12 F91-F92) | Task 12 |
| Conversations are kept by Cordin and sent with each message; opt-in long-term memory is one AgentCore Memory that only the backend calls, filed per agent and member (ADR-0014) | **Validated** (offline; live product test, Task 13 F101-F104) | Task 13 |
| A version with test cases goes live only if they pass on its own harness, or an owner overrides with a reason; AgentCore Evaluations scores are information (ADR-0015) | **Validated** (offline; live product test, Task 14 F112-F114) | Task 14 |
| Web pages are read by web connectors: an owner lists hosts, and Cordin's Lambda behind the shared gateway checks every redirect (ADR-0012) | **Validated** (offline; live redirect attacks refused, Task 11 F77) | Task 11b |
| Runner sends no `InvokeHarness` overrides (`tools`, `allowedTools`, `model`, `systemPrompt`, `skills`) | Accepted design, required (R3 F24: an override widened tool access) | Task 8 |
| Connector responses trimmed in our code; target response schemas do not trim | **Validated**: an interceptor Lambda on both gateways keeps only declared fields and caps results at 20 KB, failing closed (ADR-0004c; Task 10c live run 4) | Task 10c |
| Typed `ModelRef` + tested capability registry | Accepted design | R1, Task 3 |
| Usage in estimated micro-USD from registry prices; platform $5, user $2, workspace $1 monthly budgets; reserve-then-settle with expiring leases; unknown usage charged the full reservation; 2/5 active runs, 10 starts a minute (ADR-0006) | Validated offline (`tests/db/test_usage_repository.py`, `test_usage_api.py`, `test_test_chat_service.py`) | Task 6 |
| Runners keep a `UsageMeter` current outside the event stream, so a closed stream still reports usage | Validated for both runners | Task 6, Task 8 |
| Harness runner: four-field request (no overrides), server-generated session IDs, session stopped after each run by harness ARN, runtime charged at 128 micro-USD a second; API key runs use the backend's AWS sign-in (ADR-0016); compiler always sends `allowedTools` (ADR-0008) | **Validated** (offline tests, live findings F29-F33) | Task 8 |
| Local DynamoDB testing: official DynamoDB Local JAR on Java 17, no Docker (ADR-0002a) | Validated | Task 3 tests |
| Tenant-scoped single-table storage; ETag/If-Match concurrency (ADR-0002a) | Validated | Task 3 tests |
| Normalized run events shared by both runners; local Strands runner; SSE test chat (ADR-0002b) | Validated | Task 4 tests, live test |
| Version pinning + deployment manifests; KB as mutable dependency | Accepted design (ADR-0005) | R4, Task 7 |
| Lifecycle: immutable versions, deployments approved after the `candidate` build; `require_approval` workspace setting (off by default, needs two owners); builders may roll back (ADR-0005) | Validated offline with the local builder (`tests/db/test_publishing_api.py`, `test_lifecycle_repository.py`); AWS build in Task 9 | Task 7a, Task 9 |
| Audit log written in the same transaction as each change (members, invites, settings, budget, versions, deployments, rollback, deletion); owners read it | Validated offline | Task 7a |
| Invoke runs the live deployment (any role, or an API key); keys are `ck_<id>.<secret>`, SHA-256 stored, scoped to listed agents, 90-day default expiry, own budget meter, owned by the workspace (ADR-0007) | Validated offline (`tests/db/test_invoke_api.py`, cross-tenant key case) | Task 7b |
| Connector revisions are immutable Gateway targets with static schemas; versions pin them in the same transaction that checks they are current; unused old revisions are deleted and their versions archived; kill-switch policies stay live (ADR-0005, ADR-0004a) | **Validated** (offline `tests/db/test_connectors_api.py`; live Task 10) | Task 10 |
| Tool gateway with IAM sign-in: each agent calls it with its own role; one Cedar policy per published version with tools, principal = the role's assumed-role ARN; exact selectors; API keys in Cordin-owned secrets behind `EXTERNAL` credential providers; SSRF checks on the server URL (ADR-0004a) | **Validated** (live findings F38–F43: per-agent tool lists, the backend's own identity sees no tools, key injected) | Task 10 |
| Drift check (D1 blocks publishing, D3 warns) before every publish and on `GET /v1/agents/{id}/drift` (ADR-0005, ADR-0004a) | **Validated** (offline; live F43); a daily check runs hosted (ADR-0017) | Task 10 |
| `Baggage` (account ID, session ID) reaches every connector's API (R3 F27, Task 10 F40) | **Accepted** (owner's choice): the gateway merges an interceptor's header with the harness's, so it cannot be removed (Task 10c F55); the interceptor's own header was dropped in Task 10d (F66) | Task 10c |
| Kill switch: one Cedar `forbid` per connector (owners) and per catalog connector (platform owner), created with `IGNORE_ALL_FINDINGS`; per-version permits stay strict (ADR-0004c) | **Validated** (blocked in 10.9 s, then absent from the agent's tool list; unblocked in 0.6 s; Task 10c F54, F56) | Task 10c |
| Connector uploads refuse response media types the gateway does not support (ADR-0004c) | **Validated** (offline; Task 10c F52) | Task 10c |
| A grant revoked at the provider is recovered by a new consent | **Validated: not on its own** (Task 10c F57): the vault keeps the dead token and no consent is asked for | Task 10c |
| Reconnect: the member asks (`POST /v1/me/connections/{id}/reconnect`, one-use flag in `cordin-<stage>-reconnect`, 10 minutes); the per-user gateway's interceptor reads the verified bearer `sub` and adds `forceAuthentication` to that member's next call; the member connects on the portal (ADR-0004d) | **Validated** (offline; live F59: the portal showed Not connected after the forced call, Connect restored GitHub; F60: a forged token is refused and leaves the flag) | Task 10c2 |
| Members finish consent only on the Consent Portal: `consent_required` carries the portal URL; run links are refused (`invalid_state`) | **Validated** (CloudTrail, Task 10c2 F58) | Task 10c2 |
| Catalog connectors (GitHub, read-only) on a second, JWT gateway: token exchange per run, managed Consent Portal with session binding, `consent_required` events only for AgentCore's links (pointing at the portal since Task 10c2), owners turn them on, API key runs refused (ADR-0004b) | **Validated** (offline; live findings F45–F51) | Task 10b |
| Acceptance gate 5: the initiating and consenting member are the same | **Met**: only the portal's own Connect completes a consent, for the member signed in there; a link from another member's run binds nothing (Task 10b live, evidence corrected in Task 10c2 F58) | Task 10b, 10c2 |
| Drift classes D1–D5 and retention: runs 90 days, audit log 400 days, harness versions cannot be deleted (ADR-0005) | Accepted design | Task 6, Task 7, Task 10 |
| One harness per deployment, never updated (replaces one per agent with named endpoints) | **Validated** (Task 9 F87-F89) | ADR-0009 |
| Harness session pinning on Runtime V2 | **Validated** (R2a F1) | R2a experiments 3, 12 |
| Harness JWT inbound: `allowedClients`, issuer, expiry, signature checks | **Validated** (R2a F2) | R2a experiments 5–10 |
| Users never hold a harness-accepted token; no command/shell path in the backend; the backend's own identity is denied both command APIs; per-agent least-privilege execution roles | **Validated** (R2a F3; Task 10d F62, F63: `cordin-dev-backend-denies`). Harness tokens are pool-wide, not per workspace: the largest remaining risk (F64) | Task 5, Task 8, Task 10d, Task 15 |
| Only per-user agents take a token, and require their workspace's claim; every other harness takes only AWS sign-in; the backend runs under its own role (ADR-0016) | **Validated** (offline; live, Task 15 F115-F121) | Task 15 |
| Hosted on Lambda: the API behind a streaming REST API, a worker fed by a queue, separate roles, sign-up by invitation (ADR-0017) | **Validated** (offline; live, Task 15 F131-F136) | Task 15 |
| Run history: text kept only for agents that record runs, readable by the person who ran it, 30 days (ADR-0018) | **Validated** (offline; live, Task 16 F137) | Task 16 |
| User identity propagates from Harness to a JWT-inbound Gateway (riskiest) | **Validated** via Cognito token exchange, `TOKEN_EXCHANGE` outbound auth (R2b F9); AUTHORIZATION_CODE is unsupported for harness to Gateway (F8) | R2b browser test |
| User logins request the `cordin-gateway/invoke` scope; tool-load failures end the run (R2b F11) | Accepted design, required | Task 5, Task 8 |
| Gateway `allowedClients` = exchange client + Consent Portal client, no audience check; tokens the backend holds for users are rejected | **Validated** (R2b F14) | R2b hardening test |
| Per-user tools need a member: Cedar also requires `username`, so the exchange client's client-credentials tokens list no tools (ADR-0010) | **Validated** (Task 10d F67, before and after, live) | Task 10d |
| Consent Portal covers our per-user OAuth flow, both ahead of a chat and inside one | **Validated** (R2b F13, F15) | R2b browser tests |
| Consent URL reaches the UI as a structured `consent_required` run event, not through model text | **Validated** (`tests/unit/test_user_tools.py`; live Task 10b F48) | Task 8, Task 10b |
| BFF refreshes access tokens before invoke; harness returns 500 for an expired token | Accepted design, required (R2a F4, R2b F16) | Task 5 |
| Publishing on AgentCore: pure compiler; durable BUILD/PROMOTE/CLEANUP jobs with leases and resume; one harness per deployment, going live by a pointer flip after approval (about 4 minutes to publish, seconds to go live); per-agent roles inside a CDK permissions boundary (ADR-0009) | **Validated** (offline tests; live publish, rollback and delete, findings F34-F37) | Task 9 |
| Acceptance gate 3: a bad v2 rolled back to v1 | **Met**: pointer flip 0.02 s, v1 answered 11.6 s after the rollback (Task 9 live) | Task 9 |
| Acceptance gate 2: direct harness access, cross-tenant access, session replay and both command APIs blocked | **Met** (Task 10d F62, F63; `test_cross_tenant.py`); F64 closed in Task 15 | Task 10d |
| Acceptance gate 4: published versions stable despite connector, schema and policy edits; drift detected | **Met** (immutable targets and pins, ADR-0005; live drift F43; Task 10d review) | Task 10, 10d |
| HTTP edge: 256 KB body limit before the app reads, security headers on every response, no ARNs in API responses; stricter SSRF checks; tool filter node budget and stricter fail-closed; dependency audits in CI (ADR-0010) | **Validated** (offline tests; Task 10d F68, F69) | Task 10d |
| Harness versions, pre-built endpoints and pointer-based rollback (ADR-0002); retained versions and endpoints cost nothing idle | **Validated** (R1; Cost Explorer: $0.00 AgentCore on idle days 2026-12-10/11) | ADR-0002 |
| Google sign-in through Cognito; connections stay per Cognito sub | **Validated** (R2c F17) | R2c G1 |
| Cognito account linking (keeps one sub, so connections carry over) | **Validated**, only before the Google identity's first sign-in (R2c F18) | R2c G2 |
| Federated `email` never mapped onto a linkable account's `email`; no automatic linking by email | **Validated** live (Task 5c: linked Google sign-in kept the account's email; Google's address only in `custom:google_email`) | `docs/research/task-05/findings-5c.md` |
| Linking and unlinking are explicit account events; ownership keys on Cognito sub, never on email | Accepted design, required (R2c F20, F21) | ADR-0003, Task 5 |
| Product linking flow: delete-then-link by the backend, only for a profile created by that sign-in, in the same browser session | **Validated** live and offline (`tests/db/test_google_linking.py`) | Task 5c |

Out of v1 and unvalidated by choice: Microsoft Entra on-behalf-of (no M365 tenant).
