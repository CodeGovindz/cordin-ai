# Runbook: agents API with DynamoDB Local (Task 3)

> **Superseded for sign-in (Task 5b):** the `X-Dev-Tenant-Id` header is gone. Sign in in a browser as described in [task-05b-sessions.md](task-05b-sessions.md); the demo commands below that send the header now return 401.

Requires Java 17+ (`java -version`). No Docker.

## Tests

```powershell
cd backend
uv run pytest          # starts DynamoDB Local in memory automatically when needed
```

The first run downloads DynamoDB Local (~30 MB, checksum-verified) to
`%LOCALAPPDATA%\cordin\dynamodb-local`.

## Run the API against DynamoDB Local

Terminal 1:

```powershell
uv run python scripts/dynamodb_local.py run --port 8001
```

Terminal 2:

```powershell
$env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
uv run python -c "from cordin.core.config import Settings; from cordin.integrations.dynamodb import create_dynamodb_client; from cordin.repositories.table import create_table; s=Settings(); create_table(create_dynamodb_client(s), s.dynamodb_table)"
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

Data is in memory and disappears when DynamoDB Local stops (`--persist` keeps it).

## Demo

```powershell
$h = @{ "X-Dev-Tenant-Id" = "acme"; "Content-Type" = "application/json" }
$body = '{"name":"Support triage","instructions":"Classify the ticket.","model":{"provider":"bedrock","model_id":"us.amazon.nova-2-lite-v1:0"}}'
$r = Invoke-WebRequest -Method Post http://127.0.0.1:8000/v1/agents -Headers $h -Body $body
$r.StatusCode; $r.Headers.ETag; $id = ($r.Content | ConvertFrom-Json).id

# Update needs the ETag; a stale one returns 412
Invoke-WebRequest -Method Put "http://127.0.0.1:8000/v1/agents/$id" -Headers ($h + @{ "If-Match" = '"1"' }) -Body $body

# Another tenant cannot see it: 404
Invoke-WebRequest "http://127.0.0.1:8000/v1/agents/$id" -Headers @{ "X-Dev-Tenant-Id" = "other" }
```

Or use Swagger at http://127.0.0.1:8000/docs.

`X-Dev-Tenant-Id` works only outside production and disappears in Task 5.
