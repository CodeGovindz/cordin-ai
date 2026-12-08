# ADR-0002b: Normalized run events, the local Strands runner and test chat

- **Status:** Accepted
- **Date:** 2026-12-08
- **Evidence level:** Validated (`tests/unit/test_local_runner.py`, `test_harness_mapping.py`,
  `tests/db/test_test_chat_*.py`, live `tests/integration/test_local_runner_live.py`)
- **Related tasks:** Task 4 (Task 8 reuses the harness mapping)

## Context

Agents will run in two engines: in-process Strands for test chat and development, and
AgentCore Harness for published agents (Task 8). The API, metering and run history must
not depend on which engine ran.

## Decision

**One event model** (`runners/events.py`): `run_started`, `text_delta`, `tool_call`,
`tool_result`, `usage`, then exactly one terminal `done` (with a normalized `StopReason`)
or `error` (stable `code`, generic message). Engine stop reasons map to ours
(`limit_turns` and `max_iterations_exceeded` both become `max_iterations`); unmapped values
become `other` and are logged.

**Harness mapping written now** (`runners/harness_mapping.py`) and tested against the
streams recorded in R1, so the event model is proven against both engines before Task 8.

**Local runner** (`LocalStrandsRunner`):
- `AgentLimits.max_iterations` → Strands `limits.turns`; `max_tokens_per_run` →
  `limits.total_tokens`. Strands enforces both at turn boundaries.
- `timeout_seconds` is ours: `asyncio.timeout` plus Strands' `cancel_signal`, which also
  stops an in-flight model stream.
- Retries are explicit: 3 attempts, 1–4 s backoff. Strands' default (6 attempts, up to
  240 s waits) can outlast the run timeout.
- Failures are reported in-band as `error` events because the HTTP response is already
  streaming. Error codes are classified (`throttled`, `model_access_denied`,
  `model_unreachable`, `internal_error`); exception text is logged, never sent.

**Test chat** (`POST /v1/agents/{id}/test-chat`, SSE): the agent is loaded and the `Run`
record created *before* streaming, so a missing agent is an ordinary 404. The outcome is
written in a shielded cancel scope so a client disconnect still records `cancelled`, and
the runner is closed with `aclosing` at once. `GET /v1/runs/{id}` returns the record.
A run's outcome can be written only once (conditional update on `status = running`).

## Findings while building (Strands 1.69)

- A response that hits its output cap raises `MaxTokensReachedException` instead of
  returning a result; the runner maps it to `done` with `max_tokens`.
- Strands emits `force_stop` immediately before re-raising the exception that stopped the
  loop. Mapping `force_stop` as terminal hid the real cause (a test caught it); the
  exception now decides the error code.
- Throttling is retried inside Strands, so a throttled model is not an immediate error.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Pass raw engine events to clients | Couples clients and storage to one engine; Task 8 would break them. |
| `sse-starlette` | Our format is five lines; a dependency adds nothing. |
| Strands' default retry policy | Waits up to 240 s, longer than the run timeout. |
| Mock Bedrock with Stubber for runner tests | Converse streams are event streams and awkward to stub; a scripted `Model` runs the real Strands loop instead. |

## Consequences

- Test chat is single-turn until sessions and memory arrive (Task 13).
- Agents have no tools yet (Task 10), so tool events are covered by mapping tests and R1
  fixtures, not by live runs.

## Acceptance test

See evidence level above. Live: `uv run pytest -m aws` (fraction of a cent).
