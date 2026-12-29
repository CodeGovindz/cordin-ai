# Cordin AI threat model

Version: Task 15b, 2026-12-29 (Task 10d audit and later tasks). Scope: the dev stage as built
(backend hosted on Lambda at `api.cordin.tech`, or run locally under its own role, AWS in
us-east-1). Method: STRIDE
per trust boundary. Every control names the test or live finding that shows it; anything
without one is listed as a remaining risk.

## What is protected

| Asset | Why it matters |
|---|---|
| Cognito access tokens the backend holds for members | A harness-accepted token is a root shell in that agent's runtime session, with the agent role's credentials (R2a F3). Only per-user agents accept one, and only for their own workspace (ADR-0016) |
| Members' GitHub grants in AgentCore's token vault | Act as the member on GitHub |
| Connector API keys (Secrets Manager) | Shared credentials of a workspace's APIs |
| Workspace data in DynamoDB: agents, versions, runs, audit log, API key hashes | Tenant isolation |
| The backend role | Calls every workspace's agents, and publishes |
| The AWS account (IDs, roles, resources) | Blast radius of every other failure |

## Actors

- **Members** of a workspace, by role: viewer, builder, owner.
- **Outsiders:** signed-in members of another workspace, or anonymous callers.
- **API key holders**, limited to the agents their key lists.
- **A model or tool result** under an attacker's influence (prompt injection, a hostile API).
- **A connector owner's hostile OpenAPI document.**
- **The platform owner**, who holds AWS admin. Trusted; not modelled as an attacker.

## Trust boundaries

```
browser ──cookie──▶ backend (BFF) ──SigV4 or member token──▶ harness (per agent) ──SigV4──▶ shared tool gateway ──▶ connector APIs
   │                    │  │                     │                                  ▲ interceptor (tool filter)
   │                    │  └─SigV4 (backend role)─▶ AWS control planes, DynamoDB, Secrets Manager
API key client ─────────┘                        └─exchanged token─▶ per-user gateway ──▶ GitHub (member's grant)
browser ──────────────────────────────────────────────────────────▶ Consent Portal (AWS-hosted) ─▶ GitHub
```

## Threats and controls

### B1. Browser or API client to the backend

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| S | Session theft or fixation | `__Host-` cookie: Secure, HttpOnly, SameSite=Lax, no Domain; a new session ID at every sign-in; only hashes stored; idle and 7-day absolute expiry | `test_auth_flow.py` (`test_sign_in_never_reuses_a_cookie_value_from_before`, `test_table_stores_only_hashes_of_browser_values`, `test_idle_session_ends`) |
| S | Login CSRF, code injection | One-time `state` tied to a state cookie, PKCE, nonce, 10-minute limit | `test_callback_from_another_browser_is_refused`, `test_state_works_only_once` |
| S | Open redirect after sign-in | `return_to` must be a relative path | `test_return_to_stays_on_this_site` |
| T | Cross-site state changes | CSRF header on every method but GET/HEAD/OPTIONS, constant-time compare | `test_state_changing_requests_need_the_csrf_token` |
| I | **A token reaches the client** | Tokens never leave the server; `repr=False` on token fields | `test_sign_in_creates_a_session_and_no_token_reaches_the_browser`, `test_no_token_or_cookie_value_is_logged` |
| I | AWS identifiers reach workspaces | Deployments and drift show no ARNs | `test_deployments_never_show_aws_arns_or_the_account`, `test_role_and_gateway_drift_name_resources_without_arns` |
| I | Framing, sniffing, caching of API responses | CSP `default-src 'none'; frame-ancestors 'none'`, nosniff, DENY, no-referrer, HSTS, no-store on every response | `test_http_guard.py` |
| I | Internal errors leak details | One error shape; stack traces and AWS text only in logs | `test_unexpected_error_does_not_leak_internals` |
| D | Huge bodies parsed before sign-in | 256 KB limit before the app reads the body | `test_a_larger_body_is_refused_before_the_app_sees_it`, `test_a_streamed_body_is_counted_too` |
| D | Spend exhaustion | Per-workspace budgets, active-run and rate limits, reservations before a run | ADR-0006, `test_usage_api.py` |
| E | **Cross-tenant access** | Every repository key built from the caller's tenant; membership re-read per request | `test_cross_tenant.py`: every `/v1` route, three attack styles; the route walk fails on a new route without a case |
| E | Role escalation | Role checks per route; last owner kept; self-approval refused | `test_workspaces_api.py`, `test_publishing_api.py` |
| E | API key used beyond its agents | `agent_ids` checked before anything is reserved; per-user-tool agents refuse keys | `test_invoke_api.py`; live F65 |

The hosted address (ADR-0017):

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| S | A stranger creates an account and spends the budget | A pre sign-up trigger accepts only invited addresses, password and Google, and refuses when the list cannot be read | `test_pre_signup.py`; F129 |
| S | A password sign-up names an invited Google address | Judged by `email` only | F129 |
| S | A removed person still gets in | `invite.py remove` disables the account, signs it out and revokes their keys; a browser session ends at its next refresh, within 15 minutes | F130 |
| T | Around the custom address | The REST API's own address is disabled; TLS 1.2 | `test_the_only_way_in_is_the_rate_limited_custom_address` |
| I | API docs or the paid deep check exposed | Off in `prod` | F133 |
| D | Request floods | 10 a second, burst 20, for the whole API. **Remaining:** not per caller, and 10 executions at once is the account's limit | F128, F135 |
| E | The public function creates roles or agents | Its role has no IAM write and no harness create; only the worker's does | `test_the_api_cannot_create_roles_or_harnesses` |
| T | A test case that writes is run twice | An interrupted evaluation fails instead of running again | `test_interrupted_test_cases_are_never_run_again` |

### B2. Backend to AWS

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| E | Backend code reaches the command APIs | Explicit deny on the backend's identity | F63 (simulator and live) |
| E | Backend identity is too broad | A role with named actions on Cordin's resources; agent roles only inside the boundary | `test_backend_stack.py`; F119 |
| T | Out-of-band edits to harnesses, targets, policies | Drift check before every publish and on demand; D1 blocks publishing | Task 10 F43; `test_agentcore_tools.py` drift tests |
| I | Secrets in code or templates | Secrets Manager only; deploy-time references; the account ID is scanned for before each commit (a manual step) | `test_github_client_id_is_a_deploy_time_reference`; `detect aws credentials` hook |

### B3. Backend to a harness

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| S | Forged or altered tokens | Authorizer checks signature, issuer, client, expiry | R2a 5–10; F62 |
| S | The wrong kind of sign-in | A per-user harness refuses SigV4; every other harness refuses tokens | F62, F117, F119 |
| T | Per-call overrides widen tools or prompts | The request has four fields only | `test_the_request_has_exactly_four_fields` |
| T | Session replay or joining | Server-made session IDs; session pinning; stop after each run | R2a F1, F62, Task 8 F29 |
| E | Command API with a member's token | Members never hold one (B1 "token reaches the client") | R2a F3, F62 (`echo` still runs for a token holder) |
| E | A leaked token works on another workspace's harness | Only per-user harnesses take tokens, and require their workspace's claim (was F64) | F116, F121; `test_workspace_tokens.py` |
| E | A revoked member's token keeps working | **Remaining (Task 8 F31):** up to its 15-minute life; the BFF checks the session before every run | ADR-0008 |

### B4. Harness to the tool gateways

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| E | An agent calls tools it was not given | Cedar permit per version, exact selectors; kill switch `forbid` | Task 10 F38; Task 10c F54, F56 |
| E | A shell in a runtime uses the agent role on the shared gateway | The role reaches only that agent's tools (Cedar principal = the role) | Task 10 F38 |
| S | Machine tokens from the exchange client call per-user tools | Cedar requires a `username` claim | F67 (before and after, live) |
| S | Member's BFF token sent to the per-user gateway | Only exchange and portal clients are accepted; tools need the exchange client | F62, R2b F14 |
| T | Hostile tool results inflate or leak data | Tool filter trims to declared fields, caps at 20 KB, withholds what it cannot check (fails closed) | `test_tool_filter.py`; Task 10c |
| D | A schema that fans out ties up the shared Lambda | 5,000-node budget per operation | `test_a_schema_that_fans_out_is_cut_off_and_its_results_withheld` |
| I | Account and runtime IDs in `Baggage` reach connector APIs | **Accepted (Task 10c F55):** cannot be removed | F66 |
| E | A built-in tool gives the model a shell or file access in the runtime VM (role credentials, R2a F3) | Only `todo_write`, `retrieve_context` and AWS's Code Interpreter are offered; exact selectors; the version's hook denies anything its rules do not list, and denies when it fails | ADR-0011; `test_tool_hook.py`; Task 11 F72, F75 |
| E | Code Interpreter reaches the internet or an AWS role | AWS-managed interpreter only (`aws.codeinterpreter.v1`), capped by the agent boundary | Task 11 F74 |
| T | A harness is edited outside Cordin and serves users | Drift check before every publish and on demand; promotion refuses a harness changed since it was built; the backend's identity is denied `UpdateHarness` and `UpdateAgentRuntime`. **Remaining:** another AWS administrator's edit is live until a check (accepted, ADR-0009 amendment) | `test_a_harness_changed_after_the_build_is_not_promoted`; `test_backend_stack.py`; Task 9 F90 |
| T | Rules swapped or edited after publishing | Rules named by their SHA-256 and checked by the hook; drift compares hook names and rules | `test_rules_that_do_not_match_their_name_raise_so_the_hook_denies`, `test_missing_or_changed_rules_are_drift` |
| D | Code Interpreter spend outruns budgets | Charged an estimate per call; one call per model step reserved | `test_builtin_metering.py` |

### B5. Gateways to connector APIs

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| T/I | SSRF to internal or metadata addresses | https, port 443, host names only, no internal suffixes, public addresses only (NAT64, 6to4, Teredo unwrapped), valid labels and path | `test_connector_schema.py` |
| T/I | DNS changes after the check | **Remaining:** the gateway calls from AWS's network, so a later change reaches public or AWS addresses only | ADR-0004a |
| I | API keys exposed | `EXTERNAL` credential providers over Cordin-owned secrets; never returned | Task 10 F39 |

Web connectors (the fetch Lambda behind the shared gateway):

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| E | A redirect leads the fetch to an unlisted site or an internal address | Cordin's own function checks every hop; the harness's `web_fetch`, which does not, is not offered | ADR-0012; Task 11 F76, F77; `test_web_fetch.py` |
| T/I | A listed name resolves to a private address, or changes after the check | All addresses must be public; the connection goes to the checked address | `test_web_fetch.py` |
| S | An agent uses another workspace's host list | Hosts are keyed by the target's own name; Cedar decides which agent may call which target | ADR-0012; `test_web_fetch.py` |
| I | Account and runtime IDs reach the site in `Baggage` | The function sends its own headers only | Task 11 F77 |
| I | URLs or page text in logs | Only host, status and size are logged | `test_urls_paths_and_pages_are_never_logged` |
| D | A slow or huge page ties up the function | 15 s, 1 MB, 3 redirects; 20 s Lambda timeout | `test_web_fetch.py` |

Knowledge connectors (a Managed Knowledge Base behind the shared gateway):

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| I | One workspace's documents are searched by another | One knowledge base per connector; the target fixes it; Cedar decides which agent may call which target | ADR-0013; Task 12 F81, F82 |
| E | A caller widens a search to another knowledge base or other settings | Only the query text is open; other arguments are refused | Task 12 F82 |
| E | The gateway role searches knowledge bases that are not Cordin's | Allowed only with the `cordin:knowledge` tag | `test_the_gateway_searches_only_knowledge_bases_cordin_tagged`; F84 |
| I | Account and knowledge base IDs reach the model | The filter rewrites results and replaces errors | `test_tool_filter.py`; F92 |
| T | A hostile upload | Type, content and size checked; AWS parses it outside Cordin | `test_knowledge_api.py` |
| D | Uploads run up storage charges | 4 MB a file, 100 files a connector, 20 MB a workspace, held by DynamoDB conditions; each search charged | `test_knowledge_api.py` |

Conversations and long-term memory:

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| I | A member or workspace owner reads another's conversation | The principal is part of the key; anyone else gets 404 before anything runs | `test_nobody_else_can_use_a_conversation_not_even_an_owner` |
| I | One member's facts reach another member or agent | A namespace per agent and member, built from the session, never from the request | F98, F104; `test_members_see_and_delete_only_their_own_facts` |
| I | An API key shared by many people accumulates memory | API keys get no memory | `test_an_api_key_has_its_own_conversations`; F104 |
| E | An agent reads or writes memory itself | No memory permission in any agent role; only the backend calls it | ADR-0014 |
| T | A planted "memory" steers later runs | Only that member is affected; facts are marked as information; tool permissions still apply | F99; `test_memory_is_recalled_saved_and_charged_for_members` |
| I | Data outlives a member's deletion | Clearing memory and deleting an agent remove facts and raw exchanges | F104; `test_every_event_of_an_actor_is_deleted` |
| D | Long histories run up cost | 20 exchanges or 40 KB sent; input reserved against the budget | `test_conversations.py` |

Run history (ADR-0018):

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| I | Another member or an owner reads what someone asked | Only the person who ran it; owners read API key runs; others get 403 whether or not text was kept | `test_only_the_person_who_ran_it_reads_the_text`; `test_a_private_run_says_the_same_whether_or_not_text_was_kept` |
| I | Another workspace reads a run | Keys built from the caller's workspace | `test_cross_tenant.py` |
| I | Text is stored without anyone choosing it | Off unless the agent sets `record_runs` | `test_nothing_is_kept_unless_the_agent_records_runs` |
| I | Text outlives its conversation or agent | Deleted with either; 30-day expiry checked on read | F137; `test_the_text_is_not_read_after_thirty_days` |
| D | Huge outputs fill the table or fail writes | Cut to limits that fit one item | `test_the_largest_text_fits_in_one_item` |

Evaluation gate:

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| E | A builder weakens the gate by removing cases | Changes audited; each version keeps its own copy; the report shows them; required approval needs a second owner | `test_cases_are_copied_into_each_version` |
| E | A failed version goes live anyway | Only an owner can override, with a reason, audited; approval still applies | `test_an_override_does_not_replace_approval` |
| S | A builder overrides | `agent:approve` is checked on the route | `test_an_owner_overrides_with_a_reason_that_is_audited` |
| T | An answer steers the judge | Scores decide nothing | ADR-0015 |
| I | Another workspace reads cases or reports | Membership checked on every route | `test_cross_tenant.py` |
| I | Judged runs leave prompts and answers in CloudWatch | The harness's log group keeps them 7 days and is deleted with the harness | F106, F112 |
| D | Cases run up cost | 10 cases; budgets and run limits apply; scores are charged | `test_evaluation_api.py` |

### B6. Consent

| STRIDE | Threat | Control | Evidence |
|---|---|---|---|
| S | Another person completes a member's consent | Only the portal's own Connect completes a consent, for the member signed in there | Task 10c2 F58 |
| T | A tool result fakes a Connect prompt | `consent_required` only for AgentCore's own authorize link, and it points at the portal | `test_user_tools.py` |
| I | Authorize links shown or logged | Elicitation text never reaches previews; links never logged | `test_an_elicitation_without_a_valid_link_raises_no_event_and_hides_its_text` |
| E | Forced re-consent for someone else | The interceptor reads the gateway-verified `sub`; flags keyed `<sub>#<catalog>` | Task 10c2 F60; `test_other_members_and_connectors_are_not_forced` |

### B7. Supply chain and repository

| Threat | Control | Evidence |
|---|---|---|
| Vulnerable dependencies | Locked dependencies; `pip-audit` (both lockfiles) and `npm audit` fail CI | F69 |
| Insecure infrastructure | cdk-nag AwsSolutions rules fail synthesis on an unacknowledged finding | `infra/tests` |
| Tampered CI actions | Actions pinned to commit SHAs; `contents: read`; no AWS credentials in CI | `.github/workflows/ci.yml` |
| Secrets committed | `detect-private-key` and `detect-aws-credentials` hooks; a manual account-ID scan before each commit | `.pre-commit-config.yaml` |

## Remaining risks

| Risk | Impact | Today | Owner |
|---|---|---|---|
| Run locally, the backend's role is assumed with an administrator's sign-in kept on the same machine | A compromised backend process could read it | Local runs only; the hosted functions have their own roles; command APIs denied to all | Accepted |
| One caller can use up the API's request rate or the account's 10 executions | Others get 429 or 500 | Rate limit; per-user run limits; concurrency increase with AWS | Open |
| No web application firewall | Junk requests are billed up to the rate limit | Rate limit; WAF costs more than the budget allows | Accepted |
| Closing a connection does not stop a hosted run | A run goes on spending until its time limit | 14-minute limit, budgets and reservations | Accepted |
| Task 8 F31: revoked tokens live up to 15 minutes at the harness | A copied token outlives sign-out | Tokens never leave the backend | Accepted |
| Task 10c F55: `Baggage` carries the account and runtime IDs to connector APIs | Connector owners learn AWS identifiers | Documented to owners | Accepted |
| A listed web host receives data in a URL's path or query | Data the agent holds can leave to that host | Owners choose the hosts; exact names only | Accepted |
| Anyone who can run an agent can get any text in its knowledge connectors | No per-document permissions | Owners choose which agents get which connector | Accepted |
| A test case calls a write operation for real | Data changes in a team's system at publish | Builders write the cases; documented | Accepted |
| A removed member's conversations and run text stay until they expire | Data kept up to 30 days | The member can no longer reach them; long-term memory is deleted at removal | Accepted |
| Recorded tool results can hold private data, such as a member's GitHub | Kept 30 days in the table | Off by default; readable only by that member | Accepted |
| Page text read by a web connector carries instructions to the model | The agent may misuse its other tools | Cedar limits tools to the version's list; kill switch; test cases can require `tools_not_called` | Accepted |
| R2a F3: a token holder gets a root shell and the agent role | Per-agent blast radius | Per-agent least-privilege roles under a boundary | Accepted by design |
| DNS rebinding after the connector check | The gateway may call a changed address | Re-resolved at every publish; public and AWS addresses only | Accepted |
| Task 10c2 F61: revoked GitHub grants linger for hours | Member locked out until reconnect | Reconnect path | AWS behaviour |
