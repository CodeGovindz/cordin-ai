# R2b findings: harness to JWT Gateway identity, Consent Portal, per-user GitHub token

Run 2026-12-08 and 2026-12-09 against `cordin_r2_jwt` (Nova 2 Lite), Gateway
`cordin-r2-gw` (CUSTOM_JWT, Cognito pool `cordin-r2`), Consent Portal `cordin-r2-portal`,
GitHub target `getAuthenticatedUser` (scope `read:user`, AUTHORIZATION_CODE).
Raw results: [measurements.jsonl](measurements.jsonl). Scripts: `backend/spikes/r2b_consent.py`,
`r2b_token_probe.py`, `r2b_obo.py`, `r2_bff_login.py` (`/github`, `/gateway`).

## Result

The riskiest assumption in the plan holds, with a different mechanism than planned. The
backend invokes the harness with the user's server-held Cognito access token. The harness
exchanges it at Cognito (RFC 8693 token exchange, through AgentCore Identity) for a token
for the same user and calls the Gateway with it. The Gateway then uses that user's GitHub
token, which the user stored earlier through the Consent Portal. Browser test as
`r2-you@example.com`: the agent called `github___getAuthenticatedUser` and answered with
the owner's GitHub login.

## Findings

**F8. A harness cannot call a Gateway with the AUTHORIZATION_CODE grant.** The API
reference says so for `HarnessGatewayOutboundAuth`, even with `defaultReturnUrl`. The
symptom is that the tool fails to load: `GetResourceOauth2Token ... You must provide a
ResourceOauth2ReturnUrl`. That failure fails the whole run. Root-cause probe: the harness's
workload identity is service-linked, so outside callers cannot get its tokens. With our own
workload identity (`cordin-r2-probe`), the same request fails without a return URL and
succeeds with one (an authorization URL is returned). So the harness never sends the return
URL. Adding the URL to the harness workload identity's allowed list changes nothing.

**F9. TOKEN_EXCHANGE carries user identity from harness to Gateway.** Setup:

- Cognito resource server `cordin-gateway` with scope `cordin-gateway/invoke`. The BFF login
  requests that scope.
- App client `cordin-harness-exchange` with `ALLOW_TOKEN_EXCHANGE_IMPERSONATION`.
- Credential provider `cordin-r2-cognito-obo` (CustomOauth2, `TOKEN_EXCHANGE`,
  `actorTokenContent: NONE`).
- Harness tool outbound auth: `grantType: TOKEN_EXCHANGE`, scopes
  `[cordin-gateway/invoke]`, custom parameters `subject_token_type` (access token URN) and
  `audience: cordin-gateway`.
- Gateway `allowedClients` includes the exchange client.

The Gateway found the GitHub token that the owner stored through the portal. The owner had
signed in to the portal with a different Cognito client (`cordin-consent-portal`). So the
vault keys per-user tokens by user identity, not by the app client.

Not yet proven: that the Gateway received the exchanged token and not the original one. The
Gateway still also accepts the BFF client. The hardening test below settles this.

**F10. Cognito token exchange behaves as documented.**

- It is enabled for the account. The pool uses the Essentials plan.
- A plain exchange of user A's token returned a token with the same `sub` and `iss`, issued
  to the exchange client (`client_id`). It lives no longer than the subject token (293 s
  vs 300 s) and comes with no refresh token.
- Requesting a scope the subject token does not carry fails: `InvalidParameterException:
  Requested scopes are not permitted for this subject token`. An exchange can only narrow
  access.
- Cognito would not create a client with custom scopes but no OAuth flow: `AllowedOAuthFlows
  and AllowedOAuthScopes are required...`. The exchange client therefore allows
  `client_credentials`, which nothing uses. Its secret lives only in AgentCore Identity.
- We switched the domain to Managed Login (v2) before testing, as the docs require for
  exchange at `/oauth2/token`. Whether v1 fails was not tested.

**F11. Only tokens with the gateway scope can run an agent that has Gateway tools.** User A
signs in through the admin API, so its token carries only `aws.cognito.signin.user.admin`.
Through the harness, the exchange fails ("Token exchange failed with HTTP status 400"), the
tool fails to load and the whole run ends in `runtimeClientError`. Consequences:

- Every real user login must request `cordin-gateway/invoke`.
- `HarnessRunner` must map a tool-load failure to a clear run error, not a model error.
- Tests need tokens from the authorization-code flow, or a pre-token-generation trigger.

**F12. For a user who never connected GitHub, the Gateway asks for consent through MCP URL
elicitation.** The Gateway must support MCP `2025-11-25`. With only `2025-03-26` it returns a
tool error: "URL elicitation requires MCP version 2025-11-25 or newer". With `2025-11-25`, a
direct backend call as user A gets JSON-RPC `-32042` with a `bedrock-agentcore` authorize
URL. A direct call from our backend works, so the backend MCP proxy fallback is viable.

**F13. The Consent Portal covers connecting accounts ahead of a chat.** The owner connected
GitHub on the portal, and the harness then used that token. Task 2b (our own callback) is
not needed for this case.

## Open (before R2 closes)

1. **Unconnected user with the gateway scope, through the harness.** Does the harness's MCP
   client declare URL elicitation? Does the consent URL reach our event stream? Needs a
   second browser user, such as `r2-user-b`.
2. **Hardening.** Set `allowedClients` to the exchange client only and `allowedAudience` to
   `cordin-gateway`. This should prove F9 (the Gateway receives the exchanged token). It also
   shows whether the portal still works when its client is not allowed. Gateway
   `allowedWorkloadConfiguration` could restrict callers to the harness.
3. **Connector output.** `GET /user` with `read:user` returns the whole profile, including
   private repository counts and plan. Filtering connector output and choosing scopes
   belong to R3 and Task 10.
