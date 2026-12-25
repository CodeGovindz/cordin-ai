# Task 11b runbook: web connectors

Design: [ADR-0012](../adr/0012-web-connectors.md). Live results:
[findings-11](../research/task-11/findings-11.md), F76–F78.

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-web-fetch cordin-dev-tools --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-web-fetch cordin-dev-tools --exclusively --profile cordin-dev
```

`cordin-dev-tools` changes only its gateway role's policy (invoke the fetch function).
`cdk diff` may show that policy's `Roles` as `KNOWN_AFTER_APPLY`. On 2026-12-25 the
change set showed `Replacement: False` and the role was unchanged.

The backend needs `CORDIN_WEB_FETCH_ARN` and `CORDIN_WEB_HOSTS_TABLE`, together.
`scripts/auth_env.py --agentcore` sets both from the stack's outputs. Without them,
creating a web connector returns `503 web_connectors_unavailable`.

## Using them

An owner creates the connector with `web_hosts` in place of `openapi`, and no key:

```json
POST /v1/workspaces/{ws}/connectors
{"name": "Python docs", "web_hosts": ["docs.python.org", "peps.python.org"]}
```

An agent then lists it in its spec and is published as usual:

```json
"tools": [{"connector_id": "<id>", "operations": ["fetch"]}]
```

- Hosts are exact names. `example.com` does not include `www.example.com`.
- A redirect to a host outside the list is refused, so list every host a site moves to.
- New hosts are a new revision: `POST …/connectors/{id}/revisions` with `web_hosts`, then
  publish a new version.
- `PUT …/connectors/{id}/block` `{}` stops it in every version.
- List only sites that may see what the agent sees: a URL can carry data to the site.

## What exists in AWS

| Resource | Name |
|---|---|
| Fetch Lambda (512 MB, 20 s) and role | `cordin-dev-web-fetch` |
| Hosts table (retained if the stack is deleted) | `cordin-dev-web-hosts` |
| Log group (7 days) | `/aws/lambda/cordin-dev-web-fetch` |

Idle cost: nothing.

Log lines: `fetched <host> <status> <bytes> bytes`, `fetch refused "<reason>"` or
`fetch failed <error type>`. URLs, paths and page text are never logged.

## When a fetch fails

The agent gets a result with an `error` field, and the run shows the tool as succeeded.

| Error | Cause |
|---|---|
| `only https:// pages on these hosts may be read: …` | the URL or a redirect broke the rules |
| `<host> does not resolve to a public address` | DNS answered with a private or reserved address |
| `only text pages can be read, not …` | an image, PDF or other binary |
| `the site sent a compressed page` | the site ignored `Accept-Encoding: identity` |
| `this web tool is not set up` | no hosts item for the target |

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t11b_web.py run   # about 20 minutes; deletes what it creates
```

No browser sign-in is needed: it runs with the invoker's machine token.
