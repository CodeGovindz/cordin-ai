# Runbook: streaming test chat (Task 4)

> **Superseded for sign-in (Task 5b):** the `X-Dev-Tenant-Id` header is gone. Sign in in a browser as described in [task-05b-sessions.md](task-05b-sessions.md); the demo commands below that send the header now return 401.

Prerequisites: the Task 3 setup (DynamoDB Local) and AWS sign-in
(`aws login --profile cordin-dev`). Each chat costs a fraction of a cent on Nova 2 Lite.

## Start

Terminal 1:

```powershell
uv run python scripts/dynamodb_local.py run --port 8001
```

Terminal 2:

```powershell
$env:AWS_PROFILE = "cordin-dev"
$env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
uv run python -c "from cordin.core.config import Settings; from cordin.integrations.dynamodb import create_dynamodb_client; from cordin.repositories.table import create_table; s=Settings(); create_table(create_dynamodb_client(s), s.dynamodb_table)"
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

## Demo

```powershell
$h = @{ "X-Dev-Tenant-Id" = "acme" }
$body = '{"name":"Support triage","instructions":"You triage support tickets. Reply in two short sentences.","model":{"provider":"bedrock","model_id":"us.amazon.nova-2-lite-v1:0","inference":{"max_tokens":300}}}'
$agent = Invoke-RestMethod -Method Post http://127.0.0.1:8000/v1/agents -Headers $h -ContentType application/json -Body $body

'{"message":"My invoice was charged twice. Which team should handle this?"}' | Set-Content msg.json -NoNewline -Encoding ascii
curl.exe -N -X POST "http://127.0.0.1:8000/v1/agents/$($agent.id)/test-chat" -H "X-Dev-Tenant-Id: acme" -H "Content-Type: application/json" --data-binary "@msg.json"
```

The stream looks like this (recorded 2026-12-08):

```
event: run_started
data: {"type":"run_started","run_id":"run_d454...","agent_id":"agt_27af...","agent_revision":1}

event: text_delta
data: {"type":"text_delta","text":"You"}
...
event: usage
data: {"type":"usage","input_tokens":71,"output_tokens":36}

event: done
data: {"type":"done","stop_reason":"end_turn"}
```

Then the run record:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/v1/runs/<run_id> -Headers $h
# status succeeded, stop_reason end_turn, input_tokens 71, output_tokens 36
```

## Event reference

| Event | Meaning |
|---|---|
| `run_started` | Run ID and the draft revision being run |
| `text_delta` | Part of the answer |
| `tool_call` / `tool_result` | A tool was called / returned (tools arrive in Task 10) |
| `usage` | Tokens used by the whole run (always sent once) |
| `done` | Finished; `stop_reason` is `end_turn`, `max_tokens`, `max_iterations`, `token_budget`, `timeout`, ... |
| `error` | Failed; `code` is `throttled`, `model_access_denied`, `model_unreachable` or `internal_error` |

If the client disconnects, the run is recorded as `cancelled`. Since Task 6 it is also
charged its full reservation (`usage_estimated: true`); see
[task-06-usage-budgets.md](task-06-usage-budgets.md).
