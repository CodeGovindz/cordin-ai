# Task 16 findings: run history

Run 2026-12-29 against the hosted API with `backend/spikes/t16_history.py run`. It deleted
what it made. Raw results: [measurements.jsonl](measurements.jsonl). Design:
[ADR-0018](../../adr/0018-run-history.md).

## Findings

**F137. Run history works hosted.** A published agent with `record_runs` kept a run's
message, answer and its Code Interpreter call, with status and result. The owner read an
API key's run; the key got 401. The agent's runs listed newest first in pages. Deleting a
conversation removed its run's text, and deleting the agent removed the rest.

**F138. A tool's result is kept as the harness returns it.** Code Interpreter's arrived as
the text `[{'type': 'text', 'text': '3367'}]`. Cordin shortens it but does not parse it.

**F139. Reading an agent hid two settings.** `GET /v1/agents/{id}` did not return `memory`
or `builtin_tools`, while an update replaces the whole spec. A client that read an agent
and saved it back would have switched them off. Found while adding `record_runs`; all
three are now always returned.
