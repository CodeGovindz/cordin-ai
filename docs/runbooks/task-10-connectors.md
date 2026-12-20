# Task 10 runbook: connectors (shared credentials)

Design: [ADR-0004a](../adr/0004a-tool-gateway-iam-and-connectors.md). A connector lets
published agents call a workspace's own HTTP API through the shared tool gateway, with
one API key that only the gateway can read.

## Turn it on

Deploy the tool gateway (and the boundary update in `cordin-dev-agents`):

```powershell
cd infra; npx cdk deploy cordin-dev-agents cordin-dev-tools --profile cordin-dev
```

`scripts/auth_env.py --agentcore` now also sets `CORDIN_TOOLS_GATEWAY_ARN`,
`CORDIN_TOOLS_POLICY_ENGINE_ID` and the two name prefixes. Without them the connector
routes and agents with tools return `503 connectors_unavailable`. Connectors need
`CORDIN_PUBLISH_TARGET=agentcore`: tools run only in published versions.

## Create a connector (owners)

```http
POST /v1/workspaces/{ws}/connectors
{
  "name": "Orders API",
  "openapi": { "openapi": "3.0.3", "info": {...}, "servers": [{"url": "https://api.example.com/v1"}], "paths": {...} },
  "auth": { "location": "header", "parameter_name": "X-API-Key", "prefix": null },
  "api_key": "..."
}
```

- Omit `auth` and `api_key` for an API without a key. `location` is `header` or `query`.
- The key is never returned; responses show `has_key`.
- Rules for the schema: one public HTTPS server on port 443 (a host name, not an IP; not
  `.local`, `.internal`, `.amazonaws.com` and similar; resolving only to public
  addresses), no server variables, local `$ref` only, 1–20 operations, at most 100 KB.
  Each operation needs an `operationId` of letters and digits with single underscores,
  at most 40 characters.
- A workspace has at most 5 connectors (`409 limit_reached`).
- If the gateway rejects the schema, the response is `502 connector_build_failed` with
  AWS's reason, and the revision is kept as `failed`. Fix the schema and post a revision.

## Change it

| Request | Effect |
|---|---|
| `POST .../connectors/{id}/revisions {"openapi": ...}` | New revision and gateway target. Published versions keep the revision they pinned. Older revisions no live, previous or candidate deployment uses are deleted |
| `PUT .../connectors/{id}/key {"api_key": ...}` | New key for every revision at once; audited |
| `DELETE .../connectors/{id}` | Refused with `409 connector_in_use` (listing the agents) while a live, previous or candidate deployment uses it. Versions that pinned it become `archived`. If it stops halfway, the connector shows `deleting: true`; repeat the DELETE |

## Use it in an agent (builders)

```json
"tools": [{ "connector_id": "con_...", "operations": ["listOrders", "getOrder"] }]
```

- At most 5 connectors per agent. An unknown connector or operation is `422
  invalid_tools` when the draft is saved.
- **Test chat on the draft runs without tools.** Creating a version pins each
  connector's current revision; the version's `tools` show what it pinned.
- To try the real tools before approval, publish with approval required and use
  `POST /v1/agents/{id}/deployments/{dep}/test-chat` while the deployment is
  `awaiting_approval` (builders and owners).

## Drift

`GET /v1/agents/{id}/drift` compares the live, previous and candidate deployments with
AWS: endpoint versions, harness settings, pinned targets and tool policies (D1), and the
live model's lifecycle (D3). Any D1 finding blocks publishing with `409 drift_detected`.
Restore the resource (or delete the agent) and publish again.

## What exists in AWS

| Resource | Name |
|---|---|
| Gateway (IAM sign-in, one per stage) | `cordin-dev-tools-<id>` |
| Policy engine (ENFORCE) | `cordin_dev_tools` |
| Gateway role | `cordin-dev-tools-gateway` |
| Target per connector revision | `r` + 10 hex |
| Secret per connector with a key | `cordin/dev/connectors/<ws>/<connector>` |
| Credential provider per connector with a key | `cordin-dev-con-<24 hex>` |
| Policy per published version with tools | `cordin_dev_<24 hex>_v<n>` |

Idle cost: $0.40 a month per connector with a key (its secret). Tool calls cost $5 per
million and policy checks $25 per million.

## Known gaps (Task 10c)

- Responses are passed to the model whole; trimming to declared fields comes with a
  gateway interceptor.
- Every connector's API receives a `Baggage` header with the AWS account ID and session
  ID (findings F40).

## Live test

```powershell
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t10_tools.py run       # about 45 minutes, under $0.05
uv run python spikes/t10_tools.py teardown  # only if a run was interrupted
```
