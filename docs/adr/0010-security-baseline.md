# ADR-0010: Security baseline after the first audit

- **Status:** Accepted. Amends ADR-0003 (decision 3), ADR-0004b (decision 3) and ADR-0004c.
- **Date:** 2026-12-24
- **Evidence level:** Validated (offline tests; live run `docs/research/task-10d/findings-10d.md`, F62–F69)
- **Related tasks:** Task 10d, 15

## Context

Task 10d audited the platform against acceptance gates 2 and 4. It reran R2a's bypass
matrix on a harness the product built, got an independent code review, and scanned the
dependencies. The threat model is `docs/security/threat-model.md`. Four gaps needed a
decision:

1. Nothing denied the command APIs to the backend's own AWS identity. ADR-0003 planned
   such a deny, but the backend still runs as an admin IAM user (Task 15 gives it a
   role).
2. Client-credentials tokens from the exchange client reached the per-user gateway's
   tools (F67).
3. The API had no request size limit and no security headers, and showed AWS ARNs to
   workspaces.
4. The tool filter passed some unchecked values through and had no work limit.

## Decision

1. **The backend's identity is denied both command APIs.** `cordin-<stage>-backend`
   creates `cordin-<stage>-backend-denies` (deny `InvokeAgentRuntimeCommand` and
   `InvokeAgentRuntimeCommandShell` on `*`). Until Task 15 it is attached to
   `StageConfig.backend_user`; Task 15 attaches the same policy to the backend role.
   The deny does not cover harness create: the builder needs it (ADR-0009), which
   corrects ADR-0003 decision 3. Since 2026-12-26 it also covers `UpdateHarness` and
   `UpdateAgentRuntime`, which the builder no longer calls (ADR-0009, amendment).
2. **Per-user tools need a member.** The per-user gateway's Cedar permit also requires
   `principal.hasTag("username")`. Exchanged tokens carry it; client-credentials tokens
   do not (measured, F67).
3. **The HTTP edge:**
   - request bodies over 256 KB are refused with 413 before the app reads them;
   - every response carries CSP `default-src 'none'; frame-ancestors 'none'`,
     `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
     `Referrer-Policy: no-referrer`, HSTS and `Cache-Control: no-store` (a route may set
     its own cache policy);
   - deployment manifests and drift findings are shown without ARNs.
4. **The tool filter fails closed in more cases:**
   - shapes are capped at 5,000 schema nodes per operation, and results over the cap
     are withheld;
   - a value of another type than declared is not passed whole;
   - non-text blocks are withheld;
   - gateway error messages are capped, keeping their code and data.

   It no longer sets a `baggage` header (Task 10c F55).
5. **Connector server URLs:** host names must be valid labels, the last starting with a
   letter. Paths use RFC 3986 characters. IPv6 addresses that embed IPv4 (NAT64, 6to4,
   Teredo, mapped) are judged by the embedded address.
6. **Dependencies:** `pip-audit` on both lockfiles and `npm audit` run in CI and fail it.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Wait for Task 15's backend role before any deny | Gate 2 names the command APIs; the deny costs nothing now and moves to the role later |
| Remove client credentials from the exchange client | Cognito requires an OAuth flow next to custom scopes (R2b F10) |
| Check `sub != client_id` in Cedar | Depends on how Cognito fills `sub` for machine tokens; `username` is the claim that marks a member |
| Bind harness tokens to a workspace now | Needs a workspace claim in tokens for members in several workspaces, or one client per workspace; design work for Task 15 (F64) |
| A body limit only at a future proxy | Nothing fronts the backend today; the ASGI limit also protects local and test servers |

## Evidence

- Live: `docs/research/task-10d/findings-10d.md` F62–F69.
- Exchanged-token claims: R2b F10 and F67 (measured).
- [Gateway interceptors](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html),
  [header propagation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html).

## Consequences

- Gate 2 is met for members, API keys and the backend's own identity. F64 (pool-wide
  harness tokens) is the largest remaining risk, owned by Task 15.
- A Cedar change on the per-user gateway can refuse valid calls for a few minutes after
  it is applied (F67: refused at 80 s, working at 223 s). Expect GitHub tools to fail
  briefly after such a change.
- New dependency advisories can fail CI on unchanged code; that is intended.
- A connector whose response schema needs more than 5,000 nodes has its results
  withheld. The schema can be simplified, since trimming still applies.

## Open uncertainties

- What the gateway does when the interceptor times out (not reproduced).
- Whether AgentCore's JWT authorizer can check a workspace claim (Task 15).

## Acceptance test

- `infra/tests/test_backend_stack.py`, `test_user_tools_stack.py::test_cedar_permits_tool_calls_only_with_exchanged_tokens`
- `infra/tests/test_tool_filter.py` (Task 10d section), `test_tool_filter_stack.py::test_bytecode_beside_the_handler_does_not_change_the_deployed_code`
- `backend/tests/unit/test_http_guard.py`, `test_connector_schema.py`, `test_user_tools.py`,
  `test_agentcore_tools.py::test_role_and_gateway_drift_name_resources_without_arns`
- `backend/tests/db/test_invoke_harness.py::test_deployments_never_show_aws_arns_or_the_account`,
  `test_cross_tenant.py::test_no_hidden_v1_routes`
- Live: `backend/spikes/t10d_security.py` (`probe`, `claims --label before|after`)
