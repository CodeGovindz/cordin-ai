# ADR-0015: Evaluation gate and deployment report

- **Status:** Accepted. Extends ADR-0005 (lifecycle, approval), ADR-0006 (metering),
  ADR-0008 (harness runner) and ADR-0009 (publishing).
- **Date:** 2026-12-28
- **Evidence level:** Validated (offline tests; spike and live test,
  `docs/research/task-14/findings-14.md`, F106–F114)
- **Related tasks:** Task 14

## Context

A published version could go live without anyone having seen it answer. ADR-0005 left a
place for evaluations between the build and approval.

## Decision

1. **An agent has up to 10 test cases,** replaced as a list by builders and audited. Each
   version keeps its own copy.
2. **A case is a message and what to check:** text the answer contains or does not
   contain, tools called or not called, and optionally `expect`, a sentence describing a
   good answer. A connector operation is matched by its own name.
3. **A built version with cases is `evaluating`** until they have run against its own
   harness. Exact checks alone decide: all pass, or the deployment is
   `evaluation_failed`. Anything that stops the run fails the gate.
4. **A failed version is held.** An owner can override it with a written reason, which is
   audited; where approval is required, it still needs approval. It can also be rejected,
   replaced by publishing again, or deleted with the agent.
5. **Each case is an ordinary run** with the machine token, budgeted, rate limited and
   charged to the publisher. Two run at once.
6. **Cases use the agent's real tools.** Agents with per-user connectors cannot have test
   cases at publish time, because no member is signed in.
7. **`expect` is scored by AgentCore Evaluations** (`Builtin.GoalSuccessRate` with the
   sentence as an assertion), after the gate, and decides nothing. Each score is charged
   2,000 micro-USD.
8. **The session of a scored case is not stopped;** it idles out after 60 s (F107).
9. **One report per deployment:** the cases and scores, who approved or overrode it, and
   the count, failures and cost of its invocations.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| AgentCore scores decide pass or fail | A judge's score can differ between runs and failed a correct refusal without an expectation (F109) |
| Exact checks only | Owner's choice: keep the AWS quality scores as information |
| Warn only | Owner's choice: a failed case blocks |
| Block with no override | A wrong case would stop releases until edited and rebuilt |
| Score before going live | Adds the telemetry wait to every publish for a result that decides nothing |
| Stop scored sessions after a delay | Another step to run and recover; idling out costs a little memory time |
| Judge with a model call of Cordin's own | Owner's choice: use AgentCore Evaluations |

## Evidence

`docs/research/task-14/findings-14.md`.

## Consequences

- Publishing an agent with cases takes longer by the case runs: 15 to 21 s for three or
  four cases (F113).
- A case that triggers a write operation writes.
- A builder can remove cases and publish. The change is audited, the report shows which
  cases ran, and required approval puts a second owner in front of it.
- The model can answer the same case differently from one build to the next.
- A version published before its cases existed has none, and rollback runs no cases.
- The idle time of a kept session is not metered by Cordin.
- Scheduled re-testing of live versions (ADR-0005, D4) is not built.

## Open uncertainties

- Ten cases at once against the per-minute start limit: a case waits up to 3 minutes.
- Whether 240 s is always enough for telemetry to arrive (seen: 12 to 55 s).

## Acceptance test

- `backend/tests/db/test_evaluation_api.py`, `tests/unit/test_evaluation.py`,
  `tests/db/test_cross_tenant.py`, `test_catalog_api.py`
- Live: `backend/spikes/t14_eval.py`, `t14_product.py`
