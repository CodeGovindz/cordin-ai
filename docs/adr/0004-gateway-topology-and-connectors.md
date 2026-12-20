# ADR-0004: Gateway topology and what a connector compiles to

- **Status:** Accepted. Decisions 1 and 4 are amended for workspace-owned connectors by
  [ADR-0004a](0004a-tool-gateway-iam-and-connectors.md): their gateway uses IAM sign-in
  and one Cedar policy per agent version. First-party per-user connectors (Task 10b)
  keep the JWT design here, on a second gateway.
- **Date:** 2026-12-14
- **Evidence level:** Validated for the topology and Cedar boundary (R3 spike,
  `docs/research/r3/findings-r3.md`); Accepted design for the connector contract
- **Related tasks:** R3, Task 8 (HarnessRunner), Task 10, 10b, 10c

## Context

Agents reach external tools through AgentCore Gateway, with user identity carried by
Cognito token exchange (ADR-0003). Cordin is multi-tenant: a user can belong to several
workspaces, and each workspace decides which connectors its agents may use. The exchanged
token carries the user's sub and the exchange client's `client_id`, but no workspace, and
the harness has no way to add one. We had to choose between one shared gateway, a gateway
per workspace, and per-workspace token clients (desk review), and to define what a
connector is in AWS terms.

## Decision

1. **One shared Gateway and one Consent Portal** for all workspaces (Option A). Inbound
   JWT with `allowedClients` = exchange client + portal client (ADR-0003).
2. **Two kinds of connector, each one Gateway target:**
   - *First-party* (GitHub, Slack, ...): uses Cordin's OAuth app and serves every
     workspace. Per-user tokens come from the Consent Portal, so a call always acts as
     the signed-in user.
   - *Workspace-owned* (custom APIs, later): belongs to one workspace, with its own
     credential.
3. **Workspace enablement is compiled into each agent's `allowedTools`** as exact
   selectors, `@<gateway tool name>/<target>___<tool>`, never `@<gateway tool name>` or
   globs. Entries are at most 64 characters, so target names are short generated IDs,
   not workspace IDs.
4. **Cedar on the Gateway in ENFORCE mode, default deny:**
   - first-party targets: permitted when `client_id` is the exchange client;
   - workspace-owned targets: one policy per target, permitted when `client_id` is the
     exchange client **and** the principal is one of the workspace's member subs.
     The backend rewrites that policy on every membership change, from DynamoDB.
5. **The runner never sends invocation overrides.** `InvokeHarness` accepts `tools`,
   `allowedTools`, `model`, `systemPrompt` and `skills` per call, and an override widened
   tool access in the spike (F24). Everything an agent may do lives in the harness
   version that the compiler built. A unit test pins the runner's request fields.
6. **Responses are trimmed in code we control.** Target response schemas do not trim
   (F25). Each connector tool declares the fields it returns, and Task 10 chooses where
   to enforce that.
7. **Denials are failures.** A Cedar denial arrives as a JSON-RPC error (`-32002`), not
   as a tool result with `isError`. The runner maps both to a failed tool call event.
8. **Shard by gateway, not by workspace,** when a limit approaches: 100 targets per
   gateway, 200 KB of policies per gateway, 400 KB of Cedar schema per engine. Each extra
   gateway has its own portal and callback URL.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| B. Gateway and portal per workspace | Users would connect each account once per workspace; a portal's Cognito client allows only 100 callback URLs (fixed); creating a workspace would take minutes of AWS setup; it adds no membership check, because the harness config still decides which gateway is used |
| C. Shared gateway, an exchange client per workspace (workspace in `client_id`) | Needs one OAuth2 credential provider per workspace; the account allows 50 |
| Cedar per workspace for first-party targets | The token carries no workspace, so Cedar cannot tell which workspace a call is for |
| Let the runner send per-invocation overrides (for experiments without a rebuild) | Lets a backend bug widen an agent's tools past the workspace's settings (F24). Public API schemas already have no override fields (architecture point 3); this rule extends that to the backend itself. Test chat runs on the local Strands runner (ADR-0002b) |

## Evidence

R3 spike, `docs/research/r3/measurements.jsonl`:

- F22: a non-member's `tools/list` omits members-only tools, and calling one is denied;
  the user's own BFF-held token gets 403 at the Gateway.
- F23: a member removed from the policy is denied on the first call after the policy is
  ACTIVE, 10.1 s after the update (updates took 6.8–13.6 s).
- F24: the configured `allowedTools` hid the tool; an `allowedTools` override exposed it
  to a member but not to a non-member.
- F25: undeclared response fields were returned. F26: no user token reached the target.

Limits: [AgentCore quotas](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html)
(policies: 10 KB each, 200 KB per gateway, not adjustable). Caller responsibility for
`InvokeHarness` input: [harness security](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-security.html).

## Consequences

- Creating a workspace needs no AWS change. Enabling a first-party connector is a
  compiler change, effective at the agent's next publish.
- A user connects GitHub once and uses it in every workspace's agents.
- Workspace-owned connectors cost one Cedar policy each, rewritten on membership changes
  (about 10 s each; 5 updates per second per account). Removal takes 10–15 s to apply.
- For first-party connectors the workspace boundary is enforced by our compiler and the
  no-override rule, not by AWS. The worst case of a bug there is a user calling a
  connector the workspace disabled, using their own account. It never exposes another
  user's credentials.
- Harness calls send a `Baggage` header with the account ID and session ID to every
  third-party API (F27). Accepted for now; Task 10 checks whether it can be dropped.
- Member lists fit about 150 subs per policy (workspaces allow 50) and about 3,000 member
  entries per gateway in total (F28).

## Open uncertainties

- Where response trimming runs: a Gateway interceptor, or Cordin-hosted connector
  targets. Moved to Task 10c (owner's choice, Task 10).
- ~~Quota for API key credential providers~~: 50 per account (L-B04D9A86), one per
  connector (Task 10).
- Whether a model can trigger a tool it was not offered by naming it. The docs say no;
  not tested. Task 10c.

## Acceptance test

- Task 8: `tests/unit/test_harness_runner.py::test_invoke_sends_no_overrides`.
- Task 10: `tests/unit/test_compiler_tools.py::test_tools_become_one_gateway_entry_and_exact_selectors`
  (exact selectors). The member policy no longer applies to workspace-owned connectors
  (ADR-0004a); it returns with first-party connectors in Task 10b.
- Task 10c: `tests/aws/test_gateway_policy.py::test_non_member_denied` (`-m aws`).
