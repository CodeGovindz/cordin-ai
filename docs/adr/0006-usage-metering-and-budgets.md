# ADR-0006: Usage metering, budgets and run-start limits

- **Status:** Accepted
- **Date:** 2026-12-15
- **Evidence level:** Validated (`tests/db/test_usage_repository.py`,
  `test_usage_api.py`, `test_test_chat_service.py`, `tests/unit/test_local_runner.py`)
- **Related tasks:** Task 6; Task 8 (the harness runner uses the same meter and
  settlement); ADR-0005 (retention)

## Context

Sign-up is open (Task 5a), and every run spends money on Bedrock. The AWS budget is $20
a month for everything. AWS Budgets only alerts; it cannot stop spending. So Cordin has
to refuse runs itself, before they start.

While planning this, we found that a client disconnecting mid-run was recorded with 0
tokens. The runner reported usage only in its last event, and a closed stream never
reaches it. With budgets, disconnecting early would have been a free way past them
(regression test `test_disconnected_run_is_not_free`).

## Decision

1. **The unit is estimated US dollars,** held as whole micro-dollars. Each model in the
   capability registry carries its on-demand price per million input and output tokens
   and the date it was read from the AWS Price List API. Nova 2 Lite (`us.` profile):
   $0.33 and $2.75 (2026-12-15). Costs round up. The AWS bill remains authoritative.
2. **Three monthly budgets (calendar month, UTC), all checked before a run starts:**

   | Budget | Default | Why |
   |---|---|---|
   | Platform | $5 | Protects the AWS bill |
   | User, across all their workspaces | $2 | A user can create 20 workspaces |
   | Workspace | $1 | Owners can lower it (`PUT /v1/workspaces/{ws}/budget`), never raise it above the default |

   Raising a default needs server configuration (`CORDIN_BUDGET_*_MONTHLY_USD`); there
   is no platform admin role yet.
3. **Reserve, then settle.**
   - Before a run starts, its worst-case cost is reserved in all three budgets:
     `max_tokens_per_run` at the higher token price (default agent: 20,000 tokens is
     $0.055).
   - When the run ends, the reservation is replaced by its actual cost.
   - Each reservation (lease) expires at the run's timeout plus 60 s. After that it
     stops counting and the next start removes it, so a crashed server cannot hold
     budget or run slots forever, and no sweeper job is needed.
4. **Unknown usage is charged the full reservation** and the run is marked
   `usage_estimated`. This applies to a client disconnect or a runner that ends without
   a terminal event. Bedrock reports a model call's tokens only at its end, so the call
   in flight was billed but its tokens are unknown (owner's choice: option a).
5. **The meter lives outside the event stream.** `Runner.run` takes a `UsageMeter` and
   keeps it current, including in its cleanup code, so the service can read it after the
   stream is closed. Its token counts are a lower bound when the run was cut short. This
   is the root-cause fix for the 0-token record. The harness runner (Task 8) must do the
   same.
6. **Run-start limits:** at most 2 active runs per user, 5 per workspace, and 10 starts
   per user per minute. Only starts that are let through count toward the per-minute
   limit.
7. **One optimistic transaction per start.**
   - Read the platform, user and workspace month items with one consistent
     `TransactGetItems`.
   - Check every budget and limit.
   - Write all three items (with the new lease) plus the per-minute counter in one
     `TransactWriteItems`, conditioned on each month item's `version`.
   - If another start or a settlement got in between, retry on fresh data, up to 5
     attempts, then return `503 busy`.
   - Settlement removes the lease and adds the cost in one transaction without a version
     condition, so it never loses to a start.
8. **Refusals happen before streaming, as JSON errors:** `429 budget_exceeded`,
   `429 too_many_active_runs` (`Retry-After: 10`), `429 rate_limited` (`Retry-After`
   until the next minute), `503 busy`. No run record is created for a refused start.
9. **Retention (ADR-0005):** run records expire after 90 days and month items 13 months
   after their month ends (DynamoDB TTL). Per-minute counters expire after 2 minutes.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Budgets in tokens | Tokens of different models cost different amounts; dollars match the AWS budget |
| Check settled spend only, no reservation | Concurrent runs could all pass the check and overshoot together |
| Reservations without expiry plus a sweeper job | Needs a scheduler we do not have; leases expire by themselves |
| Estimate the in-flight call from streamed text | More code and still a guess; the full reservation cannot be gamed by disconnecting (option b, not chosen) |
| In-memory rate limiter | Wrong as soon as there is more than one server instance |
| Workspace budget only | Open sign-up plus 20 workspaces per user would allow $20 per person |

## Evidence

- `test_concurrent_starts_never_overcommit_the_budget`: 8 threads against a budget that
  fits 3 runs; exactly 3 start. Weakening the version condition to `>=` makes it fail
  (checked 2026-12-15).
- `test_disconnected_run_is_not_free` and
  `test_runner_without_terminal_event_is_recorded_as_failed`: both fail if unknown usage
  is charged only what the meter knows.
- `test_meter_is_written_when_the_stream_is_closed_early`: the runner's cleanup writes
  the meter after `aclose()`.
- `test_user_budget_spans_workspaces`, `test_platform_budget_spans_users`,
  `test_expired_reservations_stop_counting`,
  `test_settling_an_expired_reservation_still_charges`, `test_start_rate_limit`,
  `test_refused_starts_do_not_use_up_the_rate`.
- API: `test_exhausted_budget_refuses_the_run_before_it_starts`,
  `test_second_start_in_a_minute_is_rate_limited`; the cross-tenant suite covers both new
  routes.

## Consequences

- Every run start costs one TransactGetItems (4 items) and one TransactWriteItems (4
  items); every settlement costs one TransactWriteItems (3 items). At v1 volumes this is
  a fraction of a cent a month.
- Every start writes the platform month item, so simultaneous starts contend on it and
  retry. Eight simultaneous starts succeeded within the 5 attempts in the test. The
  limit has not been measured; past it, starts get `503 busy`. Shard the item if that
  ever happens.
- A run whose last model turn goes past `max_tokens_per_run` (Strands checks between
  turns) costs more than its reservation. Settlement charges the actual cost, so a budget
  can be exceeded by at most one model call per active run.
- Prices are a dependency. When AWS changes them, the registry must change; the price
  date is shown in the registry entry.
- Leases sit in the month item where the run started. A run crossing midnight at the end
  of the month is charged to the month it started.
- Harness runtime is priced since Task 8 (ADR-0008: 128 micro-USD a session second,
  worst case reserved). Gateway calls are added in Task 10.

## Open uncertainties

- Whether Bedrock bills the full output of a call whose stream the client closed. The
  full reservation covers either case.

## Acceptance test

The tests in Evidence. Run: `uv run pytest tests/db/test_usage_repository.py
tests/db/test_usage_api.py tests/db/test_test_chat_service.py`.
