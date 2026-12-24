# ADR-0004d: Reconnecting a catalog connector

- **Status:** Accepted. Extends ADR-0004b (catalog connectors) and ADR-0004c (the tool
  filter interceptor).
- **Date:** 2026-12-24
- **Evidence level:** Validated (offline tests; live run `docs/research/task-10c2/findings-10c2.md`, F58–F61)
- **Related tasks:** Task 10c2, 10d

## Context

When a member revokes Cordin at the provider (GitHub), AgentCore keeps the dead token in
its vault. Their calls then fail with a generic internal error, no consent is asked for,
and the Consent Portal still shows them as Connected, with nothing to press (Task 10c
F57). The documented way to clear the token is `forceAuthentication: true` in the tool
call's `_meta`. The harness sends the tool calls, and ADR-0004 forbids per-call
overrides, so Cordin can add the flag only in the gateway's REQUEST interceptor. The
interceptor must know which member is calling, and must not force anyone else.

While testing, every consent link returned by a run was refused by the portal (F58).
How a member completes a new consent therefore had to be decided as well.

## Decision

1. **The member asks.** `POST /v1/me/connections/{catalog_id}/reconnect` (signed-in
   member, for themselves only, 202). It writes a one-use flag `<sub>#<catalog id>` with a
   10-minute `expires_at` to `cordin-<stage>-reconnect` (DynamoDB in AWS, TTL on, PITR),
   because the interceptor runs in AWS.
2. **The interceptor forces once.** On the per-user gateway only, `passRequestHeaders`
   is on. For a `tools/call` of a catalog tool (`githubv2___x` maps to `github`), the
   interceptor reads `sub` from the bearer token that the gateway has already verified,
   and consumes the flag with one `DeleteItem` (`ReturnValues=ALL_OLD`). If the flag
   existed and has not expired, it adds
   `{"oauthCredentialProvider": {"forceAuthentication": true}}` under
   `aws.bedrock-agentcore.gateway/credentialProviderConfiguration`. The token and headers
   are never logged. The Lambda role may only `DeleteItem` on that table. The shared tool
   gateway keeps headers off.
3. **The member reconnects on the portal.** `consent_required` carries the Consent
   Portal's URL, not the run's authorize link (F58). After the forced call the portal
   shows the connector as Not connected, and the member chooses Connect (F59). The runner
   still raises `consent_required` only for an elicitation that carries AgentCore's own
   authorize link.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Force automatically after a failed call | The failure is a generic internal error, so Cordin cannot tell a revoked grant from an outage, and every outage would reset grants |
| The backend calls AgentCore Identity itself | Needs the gateway's workload identity, which is service-managed and undocumented for this use |
| Flags in Parameter Store | No conditional one-use read; lower request limits |
| Leave request headers off | The interceptor then cannot tell which member is calling |
| Keep passing the run's authorize link | The portal refuses every link it did not start (`invalid_state`, F58) |
| Host Cordin's own session-binding callback and call `CompleteResourceTokenAuth` | Would make run links work, but means public callback pages, browser sessions and a `returnUrl` override per call; the portal already does this for Connect |

## Evidence

- Live: `docs/research/task-10c2/findings-10c2.md` F58–F61.
- [Gateway 3LO example](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-auth-ex-3lo.html)
  (`returnUrl`, `forceAuthentication`),
  [consent portal target](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-configure-consent-portal-target.html)
  ("the user must return to the consent portal"),
  [session binding](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/oauth2-authorization-url-session-binding.html).

## Consequences

- A member who revoked Cordin can recover without the platform owner: ask to reconnect,
  run an agent that uses the connector within 10 minutes, then Connect on the portal.
- Members always finish consent on the portal, from a chat or ahead of one. A run link
  from someone else's run binds nothing (acceptance gate 5, read again in findings-10c2).
- Every tool call on the per-user gateway adds one DynamoDB `DeleteItem`. If the table
  cannot be reached, the call goes on without forcing.
- The per-user gateway's interceptor now sees members' bearer tokens. It reads only
  `sub` and logs nothing from them.

## Open uncertainties

- Why a revoked token left the vault on its own after some hours (F61).
- A reconnect right after a real revocation was not run live (F61 removed the token
  first); the interceptor's effect on the vault was shown on a working token (F59).

## Acceptance test

- `infra/tests/test_tool_filter.py` (flag consumed once, only for the calling member's
  catalog tool, expired flags ignored, no headers means no force, nothing logged)
- `infra/tests/test_tool_filter_stack.py` (headers only on the per-user gateway; table
  with TTL; `DeleteItem` only)
- `backend/tests/db/test_reconnect_api.py`, `test_cross_tenant.py` (own account only)
- `backend/tests/unit/test_user_tools.py::test_a_consent_event_points_at_the_portal_and_the_link_is_never_passed_on`,
  `test_harness_runner.py::test_a_consent_request_sends_the_member_to_the_portal`
- Live: `backend/spikes/t10b_consent.py` (`reconnect A`, `forged`, `ask A`)
