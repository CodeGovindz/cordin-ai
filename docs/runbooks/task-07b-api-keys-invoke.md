# Task 7b runbook: API keys and invoking published agents

Design: [ADR-0007](../adr/0007-api-keys-and-invoke.md). Publish an agent first
([task-07a-publishing.md](task-07a-publishing.md)).

## Invoke as a signed-in member (any role)

```
POST /v1/agents/<agent>/invoke   {"message": "My invoice was charged twice."}
```

```json
{"run_id": "run_...", "agent_id": "agt_...", "version": 1, "deployment_id": "dep_...",
 "status": "succeeded", "stop_reason": "end_turn", "error": null, "text": "...",
 "input_tokens": 71, "output_tokens": 36, "cost_micro_usd": 123, "usage_estimated": false}
```

Send `Accept: text/event-stream` to get the run's events instead (same format as test
chat). An agent with no live deployment: `409 agent_not_published`.

## API keys (owners)

Create one, choosing the agents it may invoke:

```
POST /v1/workspaces/<ws>/api-keys
{"name": "Support bot", "agent_ids": ["agt_..."], "expires_in_days": 90}
```

The response holds `"key": "ck_<id>.<secret>"`. **It is shown only once.** Store it in
the calling system's secret store.

Use it from a program (no cookie):

```powershell
curl.exe -X POST "http://127.0.0.1:8000/v1/agents/<agent>/invoke" `
  -H "Authorization: Bearer <key>" -H "Content-Type: application/json" `
  --data-binary "@msg.json"
```

- `GET /v1/workspaces/<ws>/api-keys` lists keys with `status` (`active`, `revoked`,
  `expired`), never the secret.
- `DELETE /v1/workspaces/<ws>/api-keys/<key_id>` revokes a key at once.

## Rules

- A key may invoke only its listed agents; others are `404`.
- Lifetime is 1 to 365 days (default 90).
- Every bad key gets the same `401 invalid_api_key`: malformed, unknown, wrong secret,
  revoked or expired.
- Sending a session cookie and a key together: `400 ambiguous_credentials`.
- A key has its own monthly meter (budget $2, like a person) and counts toward the
  workspace and platform budgets. Its runs show `started_by: apikey:<key_id>`.
- A key belongs to the workspace and keeps working if its creator leaves.
- Creating and revoking keys appear in the audit log (`apikey.created`,
  `apikey.revoked`).

## Item layout

`APIKEY#<key_id>` / `APIKEY` holds the record with the secret's SHA-256.
`TENANT#<ws>` / `APIKEY#<key_id>` is the listing copy, without the hash. Both expire 30
days after the key does. A key's usage meter is `USER#apikey:<key_id>` / `USAGE#<month>`.
