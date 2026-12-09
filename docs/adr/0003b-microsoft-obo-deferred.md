# ADR-0003b: Microsoft Entra on-behalf-of is out of v1

- **Status:** Accepted (deferral)
- **Date:** 2026-12-09
- **Evidence level:** Documented (desk review); unvalidated by choice (no Microsoft 365 tenant)
- **Related tasks:** R2; future connector work

## Context

Microsoft 365 tools (Outlook, Teams, SharePoint) are usually reached by exchanging the
user's Entra access token for a Microsoft Graph token (Microsoft's on-behalf-of flow).
AgentCore Identity supports this: the `MicrosoftOauth2` provider uses
`JWT_AUTHORIZATION_GRANT`.

## Decision

Not in v1. Microsoft tools, when added, use the same per-user consent flow as GitHub
(Gateway target with AUTHORIZATION_CODE and the Consent Portal, ADR-0003). That needs no
on-behalf-of exchange.

## Why on-behalf-of does not fit the v1 identity design

- On-behalf-of needs the inbound token to be issued by Entra. Our harnesses accept Cognito
  tokens (ADR-0003). When Cognito federates Entra, the app receives Cognito tokens and
  never sees Entra's tokens, so there is nothing to exchange.
- A harness has a single discovery URL. Accepting Entra tokens would mean an agent's
  harness trusts one tenant's Entra instead of our pool. The BFF would then have to sign
  users in to Entra directly and hold Entra tokens.
- The owner has no Microsoft 365 tenant to test with. We do not build security-critical
  paths we cannot test.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Per-tenant harnesses trusting the tenant's Entra issuer | Possible because each agent has its own harness and belongs to one tenant. It needs a second login path in the BFF and per-tenant configuration. Revisit for enterprise tenants. |
| Cognito federates Entra, then on-behalf-of | Not possible: Cognito does not pass Entra tokens through |

## Evidence

- [On-behalf-of token exchange](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/on-behalf-of-token-exchange.html)
  (`MicrosoftOauth2` uses `JWT_AUTHORIZATION_GRANT` with `requested_token_use=on_behalf_of`).
- R2b F9: the exchange always uses the harness's inbound token as the subject.

## Consequences

Microsoft users connect their account once on the Consent Portal, like any other
connector. An enterprise sign-in that carries straight through to Microsoft tools is a
later feature.

## Open uncertainties

How enterprise tenants with their own Entra issuer fit the BFF. Planned when an enterprise
tenant and a test Microsoft 365 tenant exist.

## Acceptance test

None in v1. The decision is not to build this path.
