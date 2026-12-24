# Task 10c2 live findings: reconnecting a catalog connector

Run 2026-12-24 in us-east-1. Script: `backend/spikes/t10b_consent.py` (Task 10b's script
with the commands `reconnect A|B` and `forged`), using the application's own services and
DynamoDB Local for Cordin's records. Member A, the project owner, signed in through the
real BFF login and on the Consent Portal in a browser. Raw results:
[../task-10b/measurements.jsonl](../task-10b/measurements.jsonl) (entries from
2026-12-24). CloudTrail lookups covered `bedrock-agentcore.amazonaws.com` from
2026-12-15 on.

## Setup

- `cordin-dev-tool-filter`: the table `cordin-dev-reconnect` (TTL on `expires_at`), and
  the filter Lambda with `RECONNECT_TABLE` and `dynamodb:DeleteItem` on that table only.
- `cordin-dev-user-tools`: the interceptor now gets request headers
  (`passRequestHeaders`, `UpdateGateway` at 03:37:09). The shared tool gateway does not.
- A's workspace: GitHub on (target `githubv2`), and an agent that may call
  `getAuthenticatedUser`, published in 522 s.

## Steps and results

| Time (UTC) | Step | Result |
|---|---|---|
| 03:55:38 | A asks | `consent_required`: the token A revoked in Task 10c was already gone (F61) |
| 03:59:16 | A connects on the portal (Connect) | Connected |
| 04:00:25 | A asks | GitHub returned A's login |
| 04:00:33 | `reconnect A` | flag written, expires in 598 s |
| 04:00:43 | `forged`: a `tools/call` with an unsigned token naming A | **403**; the flag is still there |
| 04:01:02 | A asks | `consent_required`; flag consumed; CloudTrail: the gateway's `GetResourceOauth2Token` with `forceAuthentication: true` |
| 04:02–04:37 | The run's consent link opened four times, signed in to the portal and not | refused every time (F58) |
| 05:03:25 | A asks, with the runner change | `consent_required` with the portal URL |
| 05:10:39 | A connects on the portal (Connect) | Connected, with state |
| 05:11:28 | A asks | GitHub returned A's login |
| 05:11:50 | `reconnect A` | flag written |
| 05:12:10 | A asks | `consent_required` (portal URL); the table is empty |
| 05:12–05:17 | A refreshes the portal | **Not connected**, with a Connect button (F59) |
| 05:17:53 | A connects on the portal (Connect) | Connected, with state |
| 05:18:44 | A asks | GitHub returned A's login |

## Findings

**F58. The Consent Portal completes only the connections it starts.** No consent link
returned by a run has ever completed, in Task 10b or here. CloudTrail shows why:

- When a member chooses Connect, the portal's own `GetResourceOauth2Token` call carries a
  `customState` (17:39:53 and 17:52:02 on 2026-12-20, 03:59:14 here). The gateway's calls
  during a run never do, forced or not.
- Every `CompleteConsentPortalConnection` that succeeded received `session_id` and
  `state`. Every one refused with `AccessDenied` received only `session_id`, and the
  portal recorded the outcome `error=invalid_state` (2026-12-20 17:50:21, here 04:02:30
  and 04:24:36). The member signed in to the portal did not matter: at 04:24:36 it was A,
  opening A's own link.
- `Unauthenticated` (`error=session_expired`) is a separate, earlier check: no portal
  session in that browser (2026-12-20 17:51:47, here 04:18:14 and 04:37:13).
- The 2026-12-20 refusal happened before the interceptor existed (first attached
  2026-12-21 12:52), so the interceptor is not the cause.
- The gateway's `_meta` override has only `returnUrl` and `forceAuthentication`
  ([gateway 3LO example](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-auth-ex-3lo.html)),
  so a run cannot carry the portal's state.

This matches the documentation: when a target is called without a valid credential, the
user must return to the consent portal
([consent portal target](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-configure-consent-portal-target.html)).
The AWS blog's flow is the same: Connect, the provider, then `/connect/callback`
([consent portal post](https://aws.amazon.com/blogs/machine-learning/manage-end-user-oauth-consent-for-ai-agents-with-amazon-bedrock-agentcore/)).
**Change:** `consent_required` now carries the portal URL, and the run's authorize link
is not passed on. The runner still raises the event only for an elicitation that carries
AgentCore's own authorize link.

**F59. `forceAuthentication` from the interceptor drops the stored grant, and the portal
then offers Connect.** After the forced call at 05:12:10, the portal showed GitHub as Not
connected with a Connect button. Connecting there restored the member's GitHub calls.
This is what the gateway documentation says the flag does ("remove the previous
authentication from the token vault"). The reconnect path is therefore: the member asks
to reconnect, runs an agent that uses the connector, then chooses Connect on the portal.

**F60. A forged token cannot use or spend a reconnect request.** A `tools/call` with an
unsigned token naming A was refused by the gateway's JWT check (403) before the
interceptor ran, and A's flag was still there afterwards. The interceptor reads the `sub`
of tokens the gateway has already verified; it does not verify them itself.

**F61. The token A revoked in Task 10c left the vault without any action by Cordin.** On
2026-12-23 at 16:49 A's call still failed with the internal error of F57. By 2026-12-24
03:55 the next call asked for consent. The cause is unknown. F57 stands: a revoked grant
can stay for hours, and the member has no way to clear it without the reconnect path.

## Acceptance gate 5, read again

Task 10b recorded gate 5 as met because A's portal session refused a link from B's run,
and "B's own link" then connected. F58 changes both halves:

- the refusal was `invalid_state`, which every run link gets, so it did not test whose
  identity was signed in;
- B's connection at 17:52:03 followed an `InitiateConsentPortalConnection` at 17:52:02,
  so it came from B pressing Connect, not from B's link.

The gate still holds, by a stronger route. The only way to complete a consent is the
portal's Connect button, which starts the flow for the member signed in to the portal
and completes it in the same browser session. A link from someone else's run binds
nothing for anyone. ADR-0004b and the architecture table are corrected.

## Timings and cost

Publishing took 522 s; runs took 11–18 s; the teardown about 9 minutes. The reconnect
table is on demand and nearly empty, and the Lambda's extra `DeleteItem` per user-gateway
request costs fractions of a cent. Runs on Nova 2 Lite cost under $0.05 in total.

## Not tested here

- A reconnect after a real revocation on GitHub: A's revoked token had already gone
  (F61), so the forced call cleared a working token. The interceptor adds the same `_meta`
  either way, and F59 shows its effect on the vault.
- Two members with reconnect requests at once: covered offline (the flag key is
  `<sub>#<catalog>`).
