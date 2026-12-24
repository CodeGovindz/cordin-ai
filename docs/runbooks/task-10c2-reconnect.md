# Task 10c2 runbook: reconnecting a catalog connector

Design: [ADR-0004d](../adr/0004d-reconnect-catalog-connectors.md). Live results:
[findings-10c2](../research/task-10c2/findings-10c2.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-tool-filter cordin-dev-user-tools --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-tool-filter cordin-dev-user-tools --exclusively --profile cordin-dev
```

Deploy the tool-filter stack first (it creates the table the Lambda reads). Check that
only the per-user gateway passes request headers:

```powershell
aws bedrock-agentcore-control get-gateway --gateway-identifier <gateway id> --profile cordin-dev --query "interceptorConfigurations[].inputConfiguration"
```

The backend needs `CORDIN_RECONNECT_TABLE` (`scripts/auth_env.py` sets it from the
tool-filter stack's `ReconnectTableName` output). Without it the endpoint answers
`503 reconnect_unavailable`.

## Connecting, and reconnecting

Members always finish consent on the Consent Portal. A run that needs consent returns
`consent_required` (in the invoke JSON: `consent_required: [{connector, url}]`), and
`url` is the portal. Links from a run are not passed on, because the portal refuses
links it did not start (F58).

A member whose GitHub calls fail after they revoked Cordin on GitHub (Task 10c F57):

1. `POST /v1/me/connections/github/reconnect` (signed in; for their own account only).
   Answer `202` with `expires_at`, 10 minutes later.
2. Run any agent that uses a GitHub tool before then. The run returns
   `consent_required`.
3. Open the portal: GitHub now shows **Not connected**. Choose **Connect** and approve.
4. Run the agent again.

If no run uses the request within 10 minutes it lapses; ask again.

## What exists in AWS

| Resource | Name |
|---|---|
| Reconnect table (on demand, TTL `expires_at`, PITR) | `cordin-dev-reconnect` |
| Filter Lambda environment | `RECONNECT_TABLE` |
| Filter Lambda permission | `dynamodb:DeleteItem` on that table only |
| Request headers to the interceptor | per-user gateway only |

Idle cost: nothing. Each tool call on the per-user gateway adds one `DeleteItem`.

Log lines in `/aws/lambda/cordin-dev-tool-filter`: `reconnect forced` (with the catalog
ID) when a request was used; `reconnect lookup failed` if the table could not be read,
in which case the call went on without forcing.

## Live test

Servers as in the Task 10b runbook (DynamoDB Local on port 8001, the backend on port
8000, member A signed in). In `backend`:

```powershell
$env:AWS_PROFILE = 'cordin-dev'
.\.venv\Scripts\python.exe scripts\auth_env.py --agentcore | Out-String | Invoke-Expression
$env:CORDIN_DYNAMODB_ENDPOINT_URL = 'http://127.0.0.1:8001'
.\.venv\Scripts\python.exe spikes\t10b_consent.py setup       # about 9 minutes
.\.venv\Scripts\python.exe spikes\t10b_consent.py ask A       # connect on the portal if asked, then again
.\.venv\Scripts\python.exe spikes\t10b_consent.py reconnect A
.\.venv\Scripts\python.exe spikes\t10b_consent.py forged      # must be 403, flag kept
.\.venv\Scripts\python.exe spikes\t10b_consent.py ask A       # consent_required; portal shows Not connected
.\.venv\Scripts\python.exe spikes\t10b_consent.py ask A       # after Connect: A's login
.\.venv\Scripts\python.exe spikes\t10b_consent.py teardown    # about 9 minutes
```
