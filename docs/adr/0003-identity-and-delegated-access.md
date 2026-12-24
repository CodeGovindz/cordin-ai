# ADR-0003: Identity, sessions and delegated tool access

- **Status:** Accepted
- **Date:** 2026-12-09
- **Evidence level:** Accepted design, backed by spike results (R2a–R2c). The automated
  acceptance tests below are written in Task 5 and Task 8.
- **Related tasks:** R2, Task 5, Task 8, Task 10b

## Context

People sign in to Cordin's UI and API. Their agents run on AgentCore Harness (one per
agent). External tools run behind an AgentCore Gateway and must act as the signed-in person
(their GitHub, their Slack), never as a shared service account. Constraints:

- Users must never hold a token the harness accepts: any holder can run root shell
  commands in their session and reach the execution role's credentials (R2a F3).
- Customers never see AgentCore. We own login, sessions and consent screens.
- Each identity hop is checked by AWS, not only by our code, where AWS allows it.

## Decision

**1. One identity provider: a Cognito user pool.** Essentials plan, Managed Login (v2).
Login methods are Cognito accounts and Google federation; more OIDC or SAML providers come
later. GitHub, Slack and similar are tool connectors, not login methods. Cognito cannot
federate OAuth-only providers.

**2. Backend-for-frontend (BFF) sessions.**
- Confidential app client, authorization code flow with PKCE. The `state` value is bound
  to a browser cookie, which stops login CSRF.
- The browser holds only an opaque session cookie. Cognito tokens stay on the server.
- Login requests `openid email profile cordin-gateway/invoke` (R2b F11).
- The BFF refreshes the access token before each harness call. The harness answers an
  expired or rejected token with HTTP 500 (`UnrecognizedClientException`), not 401 (R2a F4,
  R2b F16), and the BFF maps that to "session expired".
- Sign-out deletes the session and revokes the refresh token.

**3. Harness inbound auth: CUSTOM_JWT with `allowedClients` = the BFF client.** Session
pinning is AWS-enforced (R2a F1). Our `SessionOwnership` record is the second check. The
backend's IAM policy explicitly denies `InvokeAgentRuntimeCommand` and `...CommandShell`
(done in Task 10d, ADR-0010). **Amended:** it cannot deny harness or endpoint updates,
because the builder makes them (ADR-0009). Each agent gets its own least-privilege
execution role.

**4. Harness to Gateway: Cognito token exchange (RFC 8693).** The harness tool uses
outbound auth with `grantType: TOKEN_EXCHANGE`:
- Credential provider: `CustomOauth2`, `onBehalfOfTokenExchangeConfig` with
  `TOKEN_EXCHANGE` and `actorTokenContent: NONE` (impersonation).
- Custom parameters: `subject_token_type` = access-token URN, `audience` = `cordin-gateway`.
- Cognito app client for the exchange: `ALLOW_TOKEN_EXCHANGE_IMPERSONATION`. Cognito also
  requires an OAuth flow next to custom scopes, so it allows `client_credentials`, which is
  unused.
- Resource server `cordin-gateway`, scope `invoke`.

The exchanged token keeps the user's `sub`, can never carry more scopes than the user's
token, and dies with it. Cognito refuses it for disabled or deleted users. AUTHORIZATION_CODE
from a harness to a Gateway is unsupported (R2b F8).

**5. Gateway inbound auth: CUSTOM_JWT with `allowedClients` = the exchange client and the
Consent Portal client, and no audience check** (R2b F14). The token the BFF holds for a user
is rejected (HTTP 403), so only exchanged tokens reach tools. The portal validates sign-ins
against this authorizer, and Cognito sign-in tokens have no `aud`. MCP versions include
`2025-11-25`, which consent prompts need (R2b F12).

**6. Per-user connector consent: Gateway targets with AUTHORIZATION_CODE, and the managed
Consent Portal.** Users connect accounts on the portal, either before a chat or from a link
inside a chat (R2b F13, F15). `HarnessRunner` reads the consent URL from the tool result
and emits a structured `consent_required` run event, so the link never depends on model
text. Task 2b (our own OAuth callback) is dropped.

**7. Account linking is explicit and user-initiated, using delete-then-link by the
backend.**
1. A signed-in user starts "Link Google". The backend stores a short-lived link intent
   bound to that session.
2. The Google sign-in creates a `Google_<id>` profile.
3. The backend checks the intent, deletes that new profile and calls
   `AdminLinkProviderForUser`.
4. The user signs in with Google once more.

This is the flow R2c tested by hand, and it needs no Lambda (R2c F18). There is no
automatic linking by matching emails.

**8. Federated `email` is never mapped onto `email`.** Google's email maps to a separate
attribute (`custom:google_email`). A linked sign-in otherwise renames the local account and
takes over its password-reset address (R2c F19). The app's contact email lives in our
database, set from verified claims.

**9. Ownership keys on the Cognito `sub`.** Tenant membership, sessions, connections and
runs all key on it. Linking and unlinking are recorded account events, because one Google
account can map to different subs over time (R2c F20, F21). After an unlink, the next Google
sign-in is a new account, and the UI says so before the user confirms.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| SigV4 to the harness, with the user ID passed by the backend | The user ID is only the backend's claim, with no check by AWS; see ADR-0003a |
| Harness to Gateway with AUTHORIZATION_CODE | Not supported by AgentCore (R2b F8) |
| Backend MCP proxy that calls the Gateway as the user | Works (R2b F12), but takes tools out of the harness loop and adds a service to run. It stays the fallback. |
| Delegation exchange (actor token) instead of impersonation | The actor's `act` claim would name one shared client for every agent. It also needs a billable client-credentials token per exchange. Revisit when tools need to tell agents apart. |
| Gateway `allowedAudience` = `cordin-gateway` | Locks out the Consent Portal (R2b F14) |
| Pre sign-up Lambda trigger for linking | One Google sign-in instead of two, but adds a Lambda, and whether the in-flight sign-in continues as the linked user is untested. Revisit if the two-step UX hurts. |
| Microsoft Entra on-behalf-of | Needs Entra-issued inbound tokens; see ADR-0003b |
| GitHub as a login method | Cognito cannot federate OAuth-only providers. GitHub is a connector. |

## Evidence

- Findings: `docs/research/r2/findings-r2a.md` (F1–F7), `findings-r2b.md` (F8–F16),
  `findings-r2c.md` (F17–F21). Raw results in `docs/research/r2/measurements.jsonl`.
- Spike scripts: `backend/spikes/r2_identity.py`, `r2_bff_login.py`, `r2b_consent.py`,
  `r2b_obo.py`, `r2b_token_probe.py`, `r2c_federation.py`.
- AWS docs:
  - [HarnessGatewayOutboundAuth](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_HarnessGatewayOutboundAuth.html)
    (no AUTHORIZATION_CODE)
  - [On-behalf-of token exchange](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/on-behalf-of-token-exchange.html)
  - [Cognito token exchange](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-token-exchange.html)
  - [Gateway elicitation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-elicitation.html)
  - [Linking federated users](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-identity-federation-consolidate-users.html)

## Consequences

- Easier: tools act as the real user, checked at three hops (harness JWT, Cognito exchange,
  Gateway JWT). Connections follow a person across login methods once linked. Consent
  screens are AWS-managed.
- Harder:
  - Every agent run with Gateway tools needs a token that carries the gateway scope.
  - Tests need tokens from the authorization-code flow, not the admin API.
  - Linking takes two Google sign-ins.
  - The pool needs Managed Login and the Essentials plan.
- To maintain:
  - The exchange client and its credential provider, plus the Gateway's client list (one
    entry per portal).
  - The `custom:google_email` mapping for every new federated provider.
  - Error mapping for the harness's 500-for-expired-token.

## Open uncertainties

- **Restrict Gateway callers to harness workload identities** (`allowedWorkloadConfiguration`).
  Untested. Resolved by R3.
- **Gateway topology**, shared or per tenant, and one portal per Gateway. Resolved by R3
  (ADR-0004).
- **Connector output filtering.** The GitHub profile tool returns far more than asked.
  Resolved by R3 and Task 10.
- **A deleted user's unexpired token.** Plain chat should still work until expiry; tool
  calls should fail at the exchange. Resolved by Task 5.

## Acceptance test

Written in Task 5 and Task 8, run with `-m aws`:

- `tests/aws/test_identity_chain.py::test_gateway_rejects_bff_token`
- `tests/aws/test_identity_chain.py::test_harness_tool_reaches_gateway_as_user`
- `tests/aws/test_identity_chain.py::test_token_without_gateway_scope_fails_run`
- `tests/aws/test_identity_chain.py::test_unconnected_user_gets_consent_required_event`
- `tests/unit/test_auth_mapping.py::test_harness_500_unrecognized_client_maps_to_session_expired`
- `tests/aws/test_linking.py::test_linked_sign_in_keeps_native_email`
