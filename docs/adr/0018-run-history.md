# ADR-0018: Run history, and who may read what a run said

- **Status:** Accepted. Extends ADR-0006 (run records) and ADR-0014 (conversations).
- **Date:** 2026-12-29
- **Evidence level:** Validated (offline tests; live test,
  `docs/research/task-16/findings-16.md`, F137–F139)
- **Related tasks:** Task 16

## Context

A run recorded its status, tokens and cost, and could be read only by its ID. Nobody could
see what an agent was asked, what it answered or which tools it called. Conversations are
private to one person, owners included.

## Decision

1. **Off by default.** An agent keeps a run's text only with `record_runs` in its spec, so
   a published version records only if it was published with the setting.
2. **What is kept:** the message, the answer and each tool call with its input and result,
   shortened: 20,000 characters of answer, 30 tool calls, 500 characters each. Failed and
   cancelled runs too.
3. **Who reads it:** the person who ran it. Owners read runs made with API keys. Everyone
   else in the workspace sees status and cost, as before. A refused reader is told the
   same whether or not text was kept.
4. **30 days,** then gone. Run records stay 90 days.
5. **Deleting** a conversation or an agent deletes the text of its runs at once.
6. **Listing:** each run also gets a row under its agent, holding only its ID, so an
   agent's runs are read newest first without a scan.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep tool names, results and timing, but no text | Too little to debug an agent with |
| Owners read everything | Breaks the promise that conversations are private |
| 90 days, like run records | More personal data held for longer, for little use |
| Record every run | Stores what people type without anyone choosing to |
| Read AgentCore's telemetry instead | Seven days in the harness's log group, deleted with the harness, and not there for draft test chats |
| Query the workspace's runs and filter by agent | Reads every run in the workspace for each page |

## Consequences

- Cordin now stores what people type for agents that record runs, up to 30 days.
- A removed member's run text stays until it expires, like their conversations.
- An API key cannot read runs, including its own.
- Runs made before this change are not in any agent's list.
- A run's text can be lost if the table fails at the end of a run; the run is still
  settled and recorded.
- There is no way to delete one run's text on request, short of deleting its conversation
  or agent.

## Acceptance test

- `backend/tests/db/test_run_history_api.py`, `tests/unit/test_run_text.py`,
  `tests/db/test_cross_tenant.py`
- Live: `backend/spikes/t16_history.py`
