# ADR-0014: Conversations and long-term memory

- **Status:** Accepted. Extends ADR-0006 (metering), ADR-0007 (API keys) and ADR-0009
  (one harness per deployment).
- **Date:** 2026-12-27
- **Evidence level:** Validated (offline tests; spikes and live test,
  `docs/research/task-13/findings-13.md`, F94-F105)
- **Related tasks:** Task 13

## Context

Each run was a single message with no past. Members need to continue a conversation, and
some agents should remember facts about them between conversations. Each publish creates a
new harness, and every agent has its own IAM role.

## Decision

### Conversations

1. **Cordin keeps the history in its own table** and sends it in `messages` with each
   request. Whole exchanges only: the newest 20, or fewer to stay within 40 KB (F94, F95).
2. **A conversation belongs to one principal (a member or an API key) and one agent.**
   Nobody else can use it, workspace owners included. It carries on across publishes and
   rollbacks.
3. Only the text of messages and answers is kept. Failed and empty answers are not.
4. **It expires 30 days after the last message.** Storage is capped at 200 KB; the oldest
   exchanges are dropped.
5. One message at a time: a second one gets `409 conversation_busy`.

### Long-term memory

6. **Off unless the agent's spec has `memory: true`.** It applies to invocations by
   members. API keys get none, since one key can stand for many people. Test chat never
   uses it.
7. **One AgentCore Memory per stage** with the built-in semantic strategy. Facts are filed
   per agent and member: `/facts/<agent>/<member>/`.
8. **Only the backend calls it.** Before a run it retrieves at most 5 facts and adds them
   to the message, marked as information and not instructions. After a successful run it
   saves the exchange. Agents get no memory permission.
9. Retrieval and saving are best effort: if AWS fails, the run goes on without memory.
10. **Members see and delete their own facts.** Deleting all of them also deletes the raw
    exchanges AWS keeps for them (F101). Deleting an agent does both for every member.
11. A retrieval is charged 500 micro-USD and a saved exchange 12.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| The harness's managed memory | It is deleted with the harness, and each publish creates a new harness |
| Conversation history in a shared AgentCore Memory | Every agent's role would need access to everyone's history |
| A user preference strategy as well | The semantic strategy already stored the preference (F97); each strategy is billed |
| Keep conversations 90 days | Owner's choice: 30 days |
| Leave raw exchanges to expire after a member clears memory | A member who clears their memory expects the messages to go too |

## Evidence

`docs/research/task-13/findings-13.md`.

## Consequences

- Facts stay until the member deletes them or the agent is deleted.
- A fact is usable about a minute after the message it came from (F96).
- Stored memories are untrusted input to the model.
- History adds input tokens to every message of a conversation.
- Deleting one conversation removes it from Cordin. The copy in AgentCore Memory, made
  only for agents with memory, expires after 30 days, and facts from it remain.
- Removing a member from a workspace does not delete their facts or conversations. They
  can no longer reach them; conversations expire, facts stay until the agent is deleted.
- Conversations of a deleted agent cannot be reached and expire.
- AgentCore keeps listing emptied sessions and actor IDs (agent and member IDs, no text).

## Open uncertainties

- Whether deleting one fact can be undone by a later extraction from the exchange it came
  from.
- A message sent just before memory is cleared might still produce a fact. In one trial,
  deleting the exchange a second after saving it produced none (F102).

## Acceptance test

- `backend/tests/db/test_conversations_api.py`, `tests/unit/test_conversations.py`,
  `tests/db/test_cross_tenant.py`
- `infra/tests/test_memory_stack.py`
- Live: `backend/spikes/t13_memory.py`, `t13_events.py`, `t13_product.py`, `t13_history.py`
