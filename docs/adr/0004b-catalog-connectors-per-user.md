# ADR-0004b: Catalog connectors with each member's own account

- **Status:** Accepted. Applies ADR-0003 decisions 4–6 and ADR-0004 (first-party
  connectors) on a second gateway, next to ADR-0004a's IAM gateway.
- **Date:** 2026-12-20
- **Evidence level:** Validated (offline tests; live run `docs/research/task-10b/findings-10b.md`, F45–F51; acceptance gate 5 met, its evidence corrected in Task 10c2 F58)
- **Related tasks:** Task 10b, 10c, 10d

## Context

Some tools must act as the member who runs the agent, with that member's own account
(their GitHub), never a shared credential. R2b proved the identity chain:

1. The harness exchanges the member's token at Cognito.
2. The gateway uses that member's OAuth token, stored through the Consent Portal.

ADR-0004a moved shared-credential connectors to an IAM gateway, so per-user tools need
their own JWT gateway. Since R2b, AgentCore's managed Consent Portal also does session
binding. Acceptance gate 5 asks for proof that the member who starts a consent and the
one who completes it are the same.

## Decision

1. **A catalog defined by Cordin** (`domain/catalog.py`). Each connector has a fixed
   OpenAPI schema, scopes and an OAuth app owned by Cordin. Each version is one gateway
   target named `<id>v<n>`, created on first use and never changed; a schema change is a
   new version. v1 has GitHub only:
   - read-only: profile, own repositories, a repository's issues, one issue;
   - the `read:user` scope (owner's choice 1 a).
2. **Owners turn a catalog connector on for their workspace; builders attach its
   operations** (owner's choice 3 a). Turning it off is refused while a live, previous
   or candidate deployment uses it, and other versions that pinned it are archived. A pin
   counter on the enablement makes turning it off fail if a version pinned the connector
   after the in-use check.
3. **The per-user gateway** `cordin-<stage>-user-tools`:
   - JWT sign-in that accepts only the token-exchange client and the portal client. The
     backend's member tokens get 403 (F49).
   - MCP `2025-11-25`.
   - A separate Cedar engine with one static policy: tool calls need a token issued to
     the exchange client. **Amended by ADR-0010:** the token must also carry `username`,
     so the exchange client's own client-credentials tokens are refused (Task 10d F67).
   - Which tools an agent may use is decided by its exact `@user/...` selectors (ADR-0004
     consequences). The exchanged token names the member, not the agent.
4. **Harness entry:** a version with catalog tools gets a second gateway entry named
   `user`, with `TOKEN_EXCHANGE` outbound auth through `cordin-<stage>-exchange`. Its
   role may fetch that one provider's token and read that one secret, and only while the
   new or a retained version uses catalog tools.
5. **Client secrets stay out of templates and chat:**
   - The exchange and portal clients' Cognito secrets are copied by
     `scripts/sync_client_secrets.py` into Secrets Manager secrets the stack creates
     (`EXTERNAL` providers).
   - The GitHub app's ID and secret are stored by the owner with
     `scripts/set_github_secret.py`.
6. **Consent:**
   - A member connects ahead of a chat on the portal, or from the `consent_required`
     run event (also in the invoke JSON as `consent_required`).
   - The runner raises the event only for an elicitation with AgentCore's own authorize
     URL, and removes that URL from the tool-result preview. It is never stored or
     logged.
   - **Amended by ADR-0004d:** the event carries the Consent Portal's URL, not the
     authorize URL. The portal completes only connections started with its own Connect
     button and refuses every run link (`invalid_state`, Task 10c2 F58).
   - The portal binds the consent to the member signed in there (gate 5; F46 is
     corrected by Task 10c2 F58).
7. **API key runs of agents with catalog tools are refused with `409
   user_tools_need_a_member`** before anything is reserved (owner's choice 2 a). A
   machine token has no member, so the exchange would fail the whole run (R2b F11).
8. **Drift** also checks the catalog target's status and schema hash, and that the
   harness version lists both gateways the manifest names.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Workspace-owned OAuth apps (owners bring their own GitHub app) | One credential provider and one consent setup per workspace; the portal lists every target of its gateway to every member |
| Our own consent callback calling `CompleteResourceTokenAuth` | The managed portal does the same check and hosts the pages (R2b F13, Task 2b dropped) |
| Run API key invocations without the user tools | Impossible without per-invocation overrides, which ADR-0004 decision 5 forbids |
| Let API key runs fail during the run | A failed run that still reserves budget, with an unclear error (owner's choice 2 a) |
| `issues:write` / `public_repo` for creating issues | Write access to every public repository of the member (owner's choice 1 a) |
| Put catalog targets in CDK | A schema change would update the target in place; the backend creates each version once (ADR-0005) |

## Evidence

- Live: `docs/research/task-10b/findings-10b.md` F45–F51, gate 5.
- [Consent portal target](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-configure-consent-portal-target.html),
  [session binding](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/oauth2-authorization-url-session-binding.html),
  [portal execution role](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-consent-portal-execution-role.html).

## Consequences

- Members connect GitHub once and use it in every workspace that turned it on.
- The portal lists the gateway's targets by their target and provider names
  (`githubv1`, `cordin-dev-github`), which members see.
- Agents with GitHub tools cannot be used with API keys.
- The Cognito clients' secrets must be re-synced if a client is replaced. The script
  also checks the portal client's callback against the live portal (F45).
- Every catalog connector needs an OAuth app registered by the platform owner, and its
  callback URL set from the stack output.

## Open uncertainties

- A grant revoked on GitHub while a member is connected is not recovered on its own
  (Task 10c F57). Resolved by the reconnect path in ADR-0004d (Task 10c2).
- A Google-only member signing in to the portal (not covered by the live run).

## Acceptance test

- `tests/db/test_catalog_api.py` (owners only, pinning, in-use refusal, the pin-count
  race, API key refusal, retained user tools)
- `tests/unit/test_user_tools.py` (schema rules, token-exchange entry, role grants,
  consent events only for AgentCore's links, pointing at the portal, preview without the
  link, drift)
- `infra/tests/test_user_tools_stack.py`, `test_agents_stack.py::test_token_exchange_reaches_only_the_exchange_provider_and_its_secret`
- Live: `backend/spikes/t10b_consent.py` (gate 5)
