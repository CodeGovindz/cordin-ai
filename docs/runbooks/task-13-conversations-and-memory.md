# Task 13 runbook: conversations and long-term memory

Design: [ADR-0014](../adr/0014-conversations-and-memory.md). Live results:
[findings-13](../research/task-13/findings-13.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-memory --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-memory --exclusively --profile cordin-dev
```

The backend needs `CORDIN_MEMORY_ID`. `scripts/auth_env.py --agentcore` sets it from the
stack's `MemoryId` output. Without it, publishing a version that uses memory returns
`409 memory_unavailable`. Conversations work without it.

## Conversations

```powershell
POST /v1/agents/{agent}/conversations            # returns {"id": "cnv_..."}
POST /v1/agents/{agent}/invoke                   # {"message": "...", "conversation_id": "cnv_..."}
GET  /v1/agents/{agent}/conversations            # yours, newest first
GET  /v1/agents/{agent}/conversations/{id}       # with its messages
DELETE /v1/agents/{agent}/conversations/{id}
```

`test-chat` accepts `conversation_id` too. Without it, a run has no past and nothing is
kept.

## Long-term memory

Turn it on in the agent's spec, then publish:

```json
{"name": "assistant", "memory": true, "instructions": "..."}
```

```powershell
GET    /v1/agents/{agent}/memory             # what is remembered about you
DELETE /v1/agents/{agent}/memory/{record}    # forget one fact
DELETE /v1/agents/{agent}/memory             # forget all, with the raw exchanges
```

A new fact appears about a minute after the message. API keys get `403 members_only`.

## Limits

| Limit | Value |
|---|---|
| History sent with a message | 20 exchanges or 40 KB |
| History stored per conversation | 200 KB |
| Conversations listed | 100 |
| Kept | 30 days after the last message |
| Facts added to a message | 5, at most 500 characters each |

## What exists in AWS

| Resource | Name |
|---|---|
| AgentCore Memory (semantic strategy, events kept 30 days) | `cordin_dev_memory` |

Cost: about $0.75 per 1,000 stored facts a month, $0.50 per 1,000 retrievals and $1 per GB
of exchanges saved (at least 12 KB each). The resource itself costs nothing. In dev,
deleting the stack deletes the memory and every fact in it.

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t13_product.py run   # about 20 minutes; deletes what it creates
```

No browser sign-in is needed: it runs with the invoker's machine token.
