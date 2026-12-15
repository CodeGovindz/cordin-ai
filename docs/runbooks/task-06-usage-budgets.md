# Task 6 runbook: usage, budgets and run-start limits

Design and reasons: [ADR-0006](../adr/0006-usage-metering-and-budgets.md).

## What happens when a run starts

1. `POST /v1/agents/{id}/test-chat` loads the agent.
2. The worst-case cost is reserved in three monthly budgets: the platform, the user and
   the workspace. The default agent (20,000 tokens, Nova 2 Lite) reserves 55,000
   micro-USD ($0.055).
3. The run streams.
4. When it ends, the reservation is replaced by the cost of the tokens it used. If the
   run ended without reporting usage (for example the client disconnected), it is
   charged the full reservation and the run record says `"usage_estimated": true`.

Refusals come back before any streaming, as normal JSON errors:

| Status and code | When | Header |
|---|---|---|
| `429 budget_exceeded` | a budget would go over (message says which) | |
| `429 too_many_active_runs` | 2 runs in progress for you, or 5 for the workspace | `Retry-After: 10` |
| `429 rate_limited` | 10 starts by you in this minute | `Retry-After` (seconds to the next minute) |
| `503 busy` | usage changed concurrently 5 times in a row | |

## Defaults (server configuration)

| Setting | Default |
|---|---|
| `CORDIN_BUDGET_PLATFORM_MONTHLY_USD` | 5 |
| `CORDIN_BUDGET_USER_MONTHLY_USD` | 2 |
| `CORDIN_BUDGET_WORKSPACE_MONTHLY_USD` | 1 |
| `CORDIN_MAX_ACTIVE_RUNS_PER_USER` | 2 |
| `CORDIN_MAX_ACTIVE_RUNS_PER_WORKSPACE` | 5 |
| `CORDIN_RUN_STARTS_PER_MINUTE_PER_USER` | 10 |

Months are calendar months in UTC.

## Demo

Sign in as in [task-05b-sessions.md](task-05b-sessions.md), then in the browser session
(or with the session cookie and `X-CSRF-Token`):

```powershell
# This month's usage for the workspace, and for you across all workspaces
GET  /v1/workspaces/<ws>/usage
# {"month":"2026-12","workspace":{"spent_micro_usd":605,"reserved_micro_usd":0,
#   "budget_micro_usd":1000000,"remaining_micro_usd":999395,"active_runs":0,"runs":1,
#   "input_tokens":1000,"output_tokens":100},"you":{...}}

# Owner only: lower the workspace budget (null restores the default)
PUT  /v1/workspaces/<ws>/budget   {"monthly_micro_usd": 50000}
# Now a test chat with the default agent (reserves 55,000) is refused:
POST /v1/agents/<agent>/test-chat {"message":"hi"}    -> 429 budget_exceeded
PUT  /v1/workspaces/<ws>/budget   {"monthly_micro_usd": null}
```

`GET /v1/runs/{id}` now shows `cost_micro_usd`, `usage_estimated` and `started_by`.

## Roles

| | viewer | builder | owner |
|---|---|---|---|
| Read usage | ✓ | ✓ | ✓ |
| Change the workspace budget | | | ✓ |

## Item layout

`PLATFORM#<id>`, `USER#<sub>` and `TENANT#<ws>` each hold `USAGE#<yyyy-mm>`, with
`spent_micro_usd`, token totals, `runs`, live `leases` (run ID to amount and expiry) and
`version`. `TENANT#<ws>` / `BUDGET` holds an owner's lower budget. `USER#<sub>` /
`RATE#<epoch minute>` counts starts. All of them expire by TTL (month items 13 months
after their month; counters after 2 minutes; runs after 90 days).

## If something looks wrong

- **Budget seems held but nothing is running:** a server stopped mid-run. Its lease
  expires at the run's timeout plus 60 s and stops counting then.
- **"failed to settle run usage" in the logs:** the run's cost was not added, so the
  budget is under-counted by that run. The run ID is in the log line.
