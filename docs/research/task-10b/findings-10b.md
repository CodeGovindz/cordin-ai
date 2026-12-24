# Task 10b live findings: per-user GitHub through the Consent Portal, and acceptance gate 5

Run 2026-12-20 in us-east-1. Script: `backend/spikes/t10b_consent.py`, which uses the
application's own `CatalogService`, `PublishingService`, `AgentCoreBuilder`, `RunService`
and `HarnessRunner`, with DynamoDB Local for Cordin's records. Two members signed in
through the real BFF login in a browser:

- **A**, the project owner, in a normal window;
- **B**, a second account created for the test, in a private window.

Both approved GitHub with the same GitHub account, so the GitHub login cannot tell their
tokens apart. The order of events and CloudTrail show whose token was stored and used.
Raw results: [measurements.jsonl](measurements.jsonl). Consent links were printed only
in the owner's terminal and are not in the results.

## Setup

- `cordin-dev-user-tools`: a JWT gateway (exchange and portal clients only), a Cedar
  engine with one policy, the Consent Portal, and the credential providers
  `cordin-dev-exchange`, `cordin-dev-portal-idp` and `cordin-dev-github`.
- The GitHub OAuth App `Cordin AI (dev)`, with AgentCore's callback URL.
- A's workspace: B invited as a builder, GitHub turned on (target `githubv1` created),
  and an agent that may call `getAuthenticatedUser`, published as version 1.

## Steps and results

| Time (UTC) | Step | Result |
|---|---|---|
| 17:38:34 | Turn GitHub on | target `githubv1` READY |
| 17:39:51 | A connects GitHub on the portal, ahead of a chat, while the agent builds | Connected |
| 17:46:57 | Publish | `live`; per-user gateway in the manifest; no tool policy |
| 17:49:25 | A asks | tool call succeeded with A's token |
| 17:50:11 | B asks (never connected) | `consent_required` event (link 1); tool result `error`; the model said CONNECT as instructed |
| 17:50:22 | **Link 1 opened in A's window** (signed in to the portal as A) | portal: "That consent link expired. The link was invalid or has already been used." A stays Connected |
| 17:51:12 | B asks again | `consent_required` again (link 2): nothing was stored for B |
| 17:52 | Link 2 opened in B's window, B signs in on the portal | Connected |
| 17:52:27 | B asks | tool call succeeded with B's token |
| 17:54:53 | A asks (checker fixed) | GitHub returned a login; the agent named it |
| 17:56:04 | A's own BFF token sent straight to the gateway | **403** |
| 17:56:11 | Invoke with a workspace API key | refused, `409 user_tools_need_a_member`, before any reservation |
| 18:06:40 | Teardown through the product | harness, role and log groups gone; GitHub off |

## Acceptance gate 5: "the initiating and consenting user are verified identical"

> **Correction (Task 10c2, F58):** the refusal below was the portal's `invalid_state`
> check, which refuses every link a run returns, whoever opens it. B's connection at
> 17:52:03 came from pressing Connect on the portal (`InitiateConsentPortalConnection`
> at 17:52:02), not from link 2. The gate still holds, because only the portal's own
> Connect can complete a consent; see
> [findings-10c2](../task-10c2/findings-10c2.md#acceptance-gate-5-read-again).

**Met.** A consent link that B's run produced was opened by A, who was signed in to the
portal. The portal refused to bind it, and B's next run still asked for consent. Only
when B opened a new link while signed in as B did B's connection appear and B's run
succeed. The binding check is AgentCore's: the portal calls `CompleteResourceTokenAuth`
with the signed-in member's identity, and AgentCore refuses a session started for
someone else. Cordin adds that the link reaches only the member whose run produced it,
as a structured event.

## Findings

**F45. The portal's host name is the gateway's ID, not its name.** The AWS blog gives
`https://<gateway-name>.consent-portal...`; the portal created for
`cordin-dev-user-tools` is at `https://cordin-dev-user-tools-<10 chars>.consent-portal...`.
The portal's Cognito client needs that URL as its callback, so the stage config records
the gateway ID after the first deploy, and `scripts/sync_client_secrets.py` checks the
callback against the live portal.

**F46. Session binding refuses another member's consent link.** (Corrected by Task 10c2
F58: the portal refuses every run link, including the member's own.) The portal shows the
same "expired, invalid or already used" message for a link started for someone else,
and stores no token for either member (gate 5 above).

**F47. The token exchange works under the agent's least-privilege role.** CloudTrail
shows two hops on every run:

1. The agent's own role calls `GetResourceOauth2Token` with `ON_BEHALF_OF_TOKEN_EXCHANGE`
   on `cordin-dev-exchange`.
2. The gateway's role calls it with `USER_FEDERATION` on `cordin-dev-github`.

The agent role needs only the exchange provider and its secret (permissions boundary,
AgentsStack). `CompleteResourceTokenAuth` did not appear among CloudTrail's management
events.

**F48. An unconnected member's tool call ends in an error result, and the runner turns
it into a structured event.** The harness returns the elicitation as an `error` tool
result. The runner checks that the link is AgentCore's authorize endpoint, then emits
`consent_required` and removes the link from the tool-result preview. The model still
sees the tool result. Told to, it answered CONNECT; a model could also repeat the link.
It is bound to the member, so repeating it to that member is harmless. Runs keep no
text, and nothing logs the link.

**F49. The member's own BFF token cannot reach per-user tools** (403), as in R2b F14,
now with the product's CDK configuration.

**F50. Tool names on the per-user gateway have no gateway prefix.** The run called
`githubv1___getAuthenticatedUser`, and the `@user/githubv1___getAuthenticatedUser`
selector allowed it, the same as on the IAM gateway (Task 10).

**F51. CDK's bundled CloudFormation schema rejects `ALLOW_TOKEN_EXCHANGE_IMPERSONATION`;
the live one accepts it.** The live `AWS::Cognito::UserPoolClient` schema types
`ExplicitAuthFlows` as free strings, and the deploy succeeded. The CDK warning
(`CloudFormation-Validate::W3030`) is acknowledged with that reason.

## Timings and cost

Turning GitHub on (first target) took about 2 s. Publishing took 501 s (harness and
endpoint). Runs took 10–13 s, and the teardown about 9 minutes. Eight runs on Nova 2 Lite
cost under $0.02. The stack's three secrets cost $1.20 a month: the exchange and portal
client secrets, and the GitHub app's. The gateway, engine, portal and target cost
nothing idle.

## Not tested here

- A model naming a tool it was not offered: Task 10c.
- A GitHub grant revoked on GitHub while connected: the next call should return a
  consent link again. Task 10c's tool inventory tests.
- A Google-only member on the portal: both test sessions belonged to user-pool
  accounts (`cognito:username` a UUID), so a Google-only account was not covered.
