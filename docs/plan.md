# Implementation Plan: Cordin AI v1 (governed agent platform)

Approved 2026-12-01. Architecture is frozen; only the listed spikes may change it.
Background research and the decision register are in [architecture.md](architecture.md).

## Requirements

- Python 3.12 + FastAPI. API-first, tested via curl/Swagger. Frontend later.
- v1 = agents; workflows are Phase 3.
- Strands and AgentCore are hidden from users; the API uses product terms only.
- 5–10 hours/week; AWS spend under $20/month.
- Fix root causes. When stuck, or when docs and behaviour disagree, stop and ask.
- Resume-grade: AWS CDK (Python), GitHub Actions, tests, ADRs, runbooks.
- Region us-east-1. One AgentCore Harness per agent.
- Microsoft OBO is out of v1 and unvalidated (no M365 tenant). Per-user OAuth is tested with GitHub or Slack.
- Identity: Cognito federation + Backend-for-Frontend. Users get only opaque session tokens.

## Working rules

- Every bug starts with a failing reproduction test; fix the root cause. No retry, sleep or broad-except workarounds without an ADR.
- An Unvalidated decision blocks dependent implementation until its spike passes.
- Spikes produce automated tests and recorded fixtures reused later.
- AWS-spending tests use `@pytest.mark.aws` and run only manually.
- The cross-tenant security suite starts in Task 5 and grows with every resource type, including Hypothesis property tests on tenant-scoped queries.
- Confirm with the owner before any AWS-changing or hard-to-reverse action.
- Each task ends with tests green, docs/ADR updated, and a runbook demo.
- `maxTokens` on every model call; least-privilege IAM; confused-deputy conditions; secrets never in env vars, DynamoDB or logs; 7-day log retention.

Every ADR states decision, alternatives, evidence, consequences, open uncertainties,
acceptance test and evidence level (template: [adr/0000-template.md](adr/0000-template.md)).

## Tasks (base hours, before 25% contingency)

### Stage A
| Task | Hours | Summary | Status |
|---|---|---|---|
| 1 Repo, tooling, health | 8 | uv, FastAPI `/health`, settings, JSON logs + request ID, error shape, ruff, mypy strict, pytest, pre-commit, CI, ADR-0001 | Done |
| 2 AWS safety, model access | 6 | `cordin-dev` IAM user via `aws login` (owner chose this over Identity Center), root keys deleted, Budgets $10/$20, `ping_model()` with `maxTokens`, `/health/deep`, model ID vs inference profile doc | Done |
| R1 Harness + model spike | 18 | Build times; 2/3/5 retained endpoints and cost; session behaviour across endpoint switches; overrides without rebuild; Claude, Nova, one external provider (tools, streaming, structured output, errors, usage). Output ADR-0002, capability registry seed, event fixtures | **Done** (ADR-0002: idle cost measured at zero; spike harness removed). Nova only; Claude and an external provider deferred by owner |
| R5 Competitor matrix | 12 | Workato, n8n, Copilot Studio: publishing, credentials, approvals, versioning, multi-tenancy, run history (primary docs only) | **Done** (`docs/research/competitor-matrix.md`) |

### Stage B
| Task | Hours | Depends on | Summary |
|---|---|---|---|
| 3 Domain model + agent CRUD | 15 | T1 | `AgentSpec`, `ModelRef`, single-table DynamoDB, tenant-scoped repository, optimistic concurrency, dev-only tenant dependency. Tests run against DynamoDB Local as a JAR on Java 17 (no Docker), started by a pytest session fixture (ADR-0002a). **Done.** Stale updates return 412 (not 409) per HTTP; tool/knowledge refs deferred to Tasks 10/12; real-DynamoDB `@aws` tests deferred until the table exists in AWS (Task 15) |
| 4 Runner + local Strands + SSE test chat | 18 | T3, R1 | `Runner` protocol, `RunEvent`s, SSE, `Run` records. **Done** (ADR-0002b). Harness event mapping also written and tested against R1 fixtures, ahead of Task 8 |
| R2 Identity and consent proof | 38 | T2 | Cognito with 2 IdPs + account linking; BFF auth code + PKCE; harness JWT `allowedClients`; session pinning tests; identity to JWT Gateway (riskiest); Consent Portal vs standard callback; command-API and override negative tests; desk ADRs (SigV4 + User-Id, OBO). Output ADR-0003 |

### Stage C
| Task | Hours | Depends on | Summary |
|---|---|---|---|
| 5 BFF auth, sessions, ownership | 22 | R2 | AuthStack, opaque sessions, account linking, roles, `SessionOwnership`, cross-tenant suite starts. **Done except `SessionOwnership`** (chat sessions arrive with Task 8; moved there) |
| 2b Public callback (conditional) | 0 (was 8) | R2 | **Dropped**: the Consent Portal covers consent before and inside a chat (ADR-0003, R2b F13, F15) |
| R3 Connector strategy + Gateway topology | 10 | R2 | Connector contract; shared Gateway + Cedar vs per-tenant Gateway + portal. ADR-0004. **Done**: one shared Gateway (ADR-0004, `docs/research/r3/findings-r3.md`) |
| R4 Lifecycle + governance | 8 | | States, approvals, pinning model, manifests, drift classes, retention policy. ADR-0005. **Done** (ADR-0005, `docs/research/r4/desk-review.md`) |

### Stage D
| Task | Hours | Depends on | Summary |
|---|---|---|---|
| 6 Usage + budgets | 10 | T4 | Per-run usage, caps, pre-run check, rate limits. **Done** (ADR-0006, `docs/runbooks/task-06-usage-budgets.md`); fixed disconnected runs being recorded as free |
| 7 Versions, manifests, lifecycle, API keys | 20 | T3 (records), R4 (approval) | Immutable pins, manifests, review/approve, audit log, hashed API keys, `/v1/invoke`. **Done.** 7a: versions, deployments, approval, rollback, routing pointer moved here from Task 9, audit log (`docs/runbooks/task-07a-publishing.md`). 7b: API keys and `POST /v1/agents/{id}/invoke` (ADR-0007, `docs/runbooks/task-07b-api-keys-invoke.md`) |
| 8 HarnessRunner | 18 | R1, R2, T5 | JWT invocation, execution role, IAM denies, `before_tool_call` Lambda, manifest-linked runs. **Done** (ADR-0008, `docs/research/task-08/findings-8.md`). `before_tool_call` moved to 10c; session ownership records to Task 13. The least-privilege execution role was proven live; creating one per agent moves to Task 9 (the builder makes them), and explicit IAM denies of the command APIs to Task 15 (the backend role). Invoke switches to this runner in Task 9 |

### Stage E
| Task | Hours | Depends on | Summary |
|---|---|---|---|
| 9 Compiler + real publishing | 25 | T7, T8 | Pure compiler, async PublishJob, retained endpoints, per-agent execution roles, invoke on the harness runner (routing pointer done in Task 7). Deployment gate. **Done** (ADR-0009, `docs/research/task-09/findings-9.md`). Gate 3 met: v1 restored 11.6 s after rolling back a bad v2 |
| 10 Connectors v1 (shared creds) | 15 | R3 | Revisioned connectors via Gateway, schema fingerprints, drift check, SSRF validation. **Done** (ADR-0004a, `docs/research/task-10/findings-10.md`). IAM sign-in on the tool gateway with one Cedar policy per agent version; test chat on drafts runs without tools, candidates are tested on DEFAULT. Response trimming and dropping `Baggage` moved to 10c |
| 10b Per-user OAuth connectors | 20 | R2, T10 | Consent Portal or 2b flow. Consent gate. **Done** (ADR-0004b, `docs/research/task-10b/findings-10b.md`). Gate 5 met: only the portal's own Connect completes a consent (evidence corrected in Task 10c2 F58). GitHub (read-only) on a second JWT gateway with the managed Consent Portal; API key runs of such agents are refused |
| 10c Tool policies | 20 | | Cedar on Gateway + hook for built-ins; tested tool inventory; `before_tool_call` Lambda (moved from Task 8); gateway interceptor for response trimming and dropping `Baggage` (moved from Task 10). **Done** (ADR-0004c, `docs/research/task-10c/findings-10c.md`). Interceptor trims results to declared fields and caps them at 20 KB; workspace and catalog kill switches (Cedar `forbid`, about 10 s); GitHub catalog v2. `Baggage` cannot be removed (accepted, F55). `before_tool_call` Lambda moved to Task 11 |
| 10c2 Reconnect revoked grants | 6 | 10c | A grant revoked on GitHub leaves a dead token in AgentCore's vault and no consent link (F57). Give members a reconnect path (`forceAuthentication` on their next call). **Done** (ADR-0004d, `docs/research/task-10c2/findings-10c2.md`). `POST /v1/me/connections/{id}/reconnect` sets a one-use flag; the per-user gateway's interceptor forces on the member's next call; the member then connects on the portal. `consent_required` now points at the portal, which refuses links it did not start (F58); gate 5 evidence corrected |
| 10d Security audit | 10 | | Full suite, threat model. Security and Governance gates. **Done** (ADR-0010, `docs/security/threat-model.md`, `docs/research/task-10d/findings-10d.md`). Gates 2 and 4 met: R2a's bypass matrix holds on a product-built harness; command APIs denied to the backend's IAM user; per-user tools need a member claim; body limit, security headers and no ARNs in the API; stricter SSRF and tool-filter checks; dependency audits in CI. Largest remaining risk: harness tokens are pool-wide, not per workspace (F64, Task 15) |

**Resume milestone (end of 10d):** ~301h base, ~376h with contingency (~50 weeks at 7.5h/week).

### After the milestone
11 Built-in tools (8h; **done**. 11a: ADR-0011, `docs/research/task-11/findings-11.md`: `todo_write`, `retrieve_context` and AWS's Code Interpreter behind a `before_tool_call` hook with content-addressed rules, Code Interpreter metered by estimate. 11b: web connectors, ADR-0012: the harness's `web_fetch` follows redirects to its own loopback (F76), so owners list hosts and Cordin's fetch Lambda reads them behind the gateway) · 12 Knowledge (22h; **done**: knowledge connectors on Bedrock Managed Knowledge Bases, ADR-0013, `docs/research/task-12/findings-12.md`: file uploads, 20 MB per workspace, searched through the gateway's built-in connector) · 13 Sessions + memory (10h; **done**: ADR-0014, `docs/research/task-13/findings-13.md`: conversations owned by one member or API key, history sent with each message, opt-in long-term memory in AgentCore Memory that only the backend calls) ·
14 Evaluation gate + correlation views (18h; **done**: ADR-0015, `docs/research/task-14/findings-14.md`: test cases run before a version may go live, owner override, AgentCore Evaluations scores as information, one report per deployment) · 15 Production hardening (18h; split. 15a security **done**: ADR-0016, `docs/research/task-15/findings-15.md`: a least-privilege backend role, harness sign-in that closes F64, memory deleted with a removed member. 15b hosting **done**: ADR-0017: the API and a publish worker on Lambda behind API Gateway at `api.cordin.tech`, sign-up by invitation, a daily drift check) · 16 Run history (**done**: ADR-0018, `docs/research/task-16/findings-16.md`: an agent's runs listed, and for agents that record them the message, answer and tool calls for 30 days).
Total v1 ~377h base, ~470h with contingency. Phase 3 workflows ~125h with contingency.

## Acceptance gates

1. **Identity:** users access only their own delegated credentials.
2. **Security:** direct harness access, cross-tenant access, session replay and both command APIs are blocked.
3. **Deployment:** v2 failure → v1 restore with measured recovery time documented.
4. **Governance:** published versions stay stable despite connector, schema and policy edits; drift is detected.
5. **Consent:** the initiating and consenting user are verified identical.
