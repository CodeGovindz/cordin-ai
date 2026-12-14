# R3 desk review: connector strategy and Gateway topology

Date 2026-12-14. Question: one shared AgentCore Gateway for all workspaces, or one Gateway
(and Consent Portal) per workspace? And what does a Cordin "connector" compile to?

## What the documentation and the account say

### Limits (account values from Service Quotas, us-east-1)

| Limit | Value | Adjustable | Matters for |
|---|---|---|---|
| Gateways per Region | 1,000 | yes | per-workspace gateways |
| Targets per gateway | 100 | yes | shared gateway: one target per connector (or per workspace-specific connector) |
| Tools per target | 1,000 | yes | |
| OAuth2 credential providers per account | **50** | yes | anything per workspace that needs its own provider |
| Workload identities | 11,000 | yes | |
| Policy engines per Region | 1,000 | **no** | |
| Policies per engine | 1,000 | **no** | per-workspace Cedar policies on one engine |
| Cedar schema per engine | 400 KB | no | grows with every tool on attached gateways |
| Consent portal sources | **exactly one gateway** per portal | no | per-workspace gateways mean per-workspace portals |
| Callback URLs per Cognito app client | **100** | **no** | each portal's callback is registered on the portal's Cognito client |
| App clients per user pool | 1,000 | yes (10,000) | |

Sources: [AgentCore quotas](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html),
[Cognito quotas](https://docs.aws.amazon.com/cognito/latest/developerguide/quotas.html),
[Consent portal prerequisites](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-consent-portal-prerequisites.html).

### How Policy (Cedar) sees a tool call

- Principal: `AgentCore::OAuthUser::"<sub>"`; every JWT claim becomes a string tag
  (`principal.getTag("client_id")`). Action: `<target>___<tool>`; a target name works as
  an action group (`action in AgentCore::Action::"<target>"`). Resource: the gateway ARN.
  No wildcard actions. Default deny; `forbid` wins.
  ([authorization flow](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-authorization-flow.html),
  [policy scope](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-scope.html),
  [principal patterns](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/example-policies-principal.html))
- `tools/list` returns only tools the principal could be permitted to call
  ([gateway with policy](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/use-gateway-with-policy.html)).
- The token our harness sends (Cognito token exchange, ADR-0003) carries the user's
  `sub`, the exchange client's `client_id`, `scope` and `aud`. **It carries no workspace.**
  A user can belong to several workspaces, and the harness tool config has no header or
  claim field to add one (`HarnessAgentCoreGatewayConfig` = `gatewayArn`, `outboundAuth`;
  `GetDerivedToken` has no client metadata).

### Per-user tokens and consent

- Each portal attaches to one gateway. The token vault keys per-user tokens to
  (workload identity, user) according to an AWS sample; each gateway has its own
  workload identity. So a user in three workspaces with per-workspace gateways would
  connect GitHub three times. (Documented in a sample, not yet verified by us.)
- R2b F13: on one gateway, a token stored through the portal was used for the same user
  across clients.

### Harness tool selection

- `allowedTools` selectors pin exact gateway tools: `@<tool name>/<target>___<tool>`
  (64 characters max per entry, globs allowed)
  ([harness tools](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html)).
  Whether the harness refuses a call to a gateway tool outside `allowedTools`, or only
  hides it from the model, is not stated.

### Cost (pricing page; independent breakdown by Serverworks, 2026-03)

| Item | Price | Cordin note |
|---|---|---|
| Gateway `tools/call` | $5 per million | `tools/list`, `initialize` not billed |
| Search API / tool index | $25 per million / $0.02 per 100 tools a month | off unless semantic search is enabled |
| Policy authorization | $0.000025 per request ($25 per million) | evaluated on `tools/list` and `tools/call` |
| Natural-language policy authoring | $0.13 per 1,000 input tokens | never used; we write Cedar |
| Identity via Gateway/Runtime | free | |

No idle cost for gateways, engines or portals. Topology does not change cost.
([pricing](https://aws.amazon.com/bedrock/agentcore/pricing/),
[Serverworks](https://blog.serverworks.co.jp/agentcore_gateway-pricing))

## Who can call the Gateway (from ADR-0003)

Only tokens from the exchange client (minted by AgentCore Identity for our harnesses) and
the Consent Portal's client. Users never hold either. So every tool call comes from a
harness whose configuration Cordin compiled for one agent in one workspace.

## Options

| | A. One shared gateway | B. Gateway per workspace | C. Shared + per-workspace exchange clients |
|---|---|---|---|
| Users connect an account | once | once per workspace | once |
| Portals and Cognito callbacks | 1 | 1 per workspace; **100-callback cap per portal client** | 1 |
| Workspace boundary enforced by | compiler + `allowedTools`; Cedar member checks for workspace-owned targets | gateway ARN in Cedar resource, plus the same compiler | `client_id` per workspace in Cedar |
| Scale limit hit first | 100 targets/gateway (adjustable), 1,000 policies/engine (fixed): shard by gateway later | callback URLs, portal count, per-gateway setup time | **50 credential providers** (one per workspace) |
| Create a workspace | nothing in AWS | gateway + portal + role + callback (minutes) | Cognito client + provider + gateway update |

Option B does not add a membership check by itself: it still trusts the harness config to
point at the right gateway. Option C puts a workspace in the token but needs one
credential provider per workspace, so it stops at 50 without a quota increase.

## Recommendation (to validate in the spike)

Option A for v1:
- One shared gateway and one consent portal. First-party connectors (GitHub, Slack, ...)
  use Cordin's OAuth apps, one target each, serving every workspace.
- Workspace enablement is compiled into each agent's `allowedTools` as exact selectors.
- One policy engine in ENFORCE: default deny; first-party targets permitted to the
  exchange client; workspace-owned targets (custom connectors, later) permitted only to
  that workspace's member subs, synced from DynamoDB on every membership change.
- Shard to more gateways (each with its own portal) only when a limit nears.

## What the spike must show (not in the docs)

1. The harness refuses a gateway tool outside `allowedTools`, even when the model asks
   for it by name, and Cedar denial of a listed tool fails safely.
2. Cedar member-sub policies work with our exchanged tokens, and how long a policy update
   takes to apply (a removed member must lose access quickly).
3. `tools/list` through the harness is filtered by Cedar.
4. Whether an OpenAPI target's response schema trims fields the upstream API returns
   (R2b open item: the GitHub profile tool returned everything).
