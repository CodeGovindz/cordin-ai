# ADR-0007: API keys and invoking published agents

- **Status:** Accepted
- **Date:** 2026-12-15
- **Evidence level:** Validated offline (`tests/db/test_invoke_api.py`,
  `tests/db/test_cross_tenant.py`)
- **Related tasks:** Task 7b; Task 8 (the harness runner replaces the local runner
  behind invoke)

## Context

Published agents must be callable by programs, not only by people in a browser. Programs
cannot use the browser session (ADR-0003), so they need a credential. A credential that
can run agents spends budget, so it must be narrow, revocable and accountable.

## Decision

1. **Invoke:** `POST /v1/agents/{agent_id}/invoke {"message"}` runs the live
   deployment's version.
   - A run stays on the deployment it started on, even if the pointer moves meanwhile
     (ADR-0002).
   - The response is JSON (text, status, tokens, cost), or SSE events with
     `Accept: text/event-stream`.
   - No live deployment: `409 agent_not_published`.
   - Budgets and limits apply as for test chat (ADR-0006).
2. **Who may invoke:** signed-in members of every role (owner's choice), or an API key.
   Sending both a session cookie and a key is refused (`400 ambiguous_credentials`), so
   which identity a request runs as is never a guess.
3. **Key format and storage:**
   - A key is `ck_<16 hex>.<43-character secret>`, with 32 random bytes in the secret.
   - Only the SHA-256 of the secret is stored, and it is compared with
     `hmac.compare_digest`. A slow password hash is unnecessary because the secret is
     random, not chosen by a person.
   - The full key appears only in the creation response, which carries
     `Cache-Control: no-store`.
   - The key ID inside the key locates its record directly, with no scan or index.
4. **Scope:** a key invokes only the agents listed when it was created (at most 20).
   Any other agent is `404`, which does not reveal that it exists. A key belongs to one
   workspace, and an `X-Workspace-Id` that names another one is `404`.
5. **Lifetime:** 90 days by default, at most 365. Owners can revoke a key at any time.
   Every bad key (malformed, unknown, wrong secret, revoked, expired) gets the same
   `401 invalid_api_key`, so a caller cannot probe which keys exist.
6. **Accountability:**
   - Runs record `started_by = apikey:<key_id>`.
   - The key has its own monthly meter and the per-user budget ($2), and its runs also
     count against the workspace and platform budgets (owner's choice).
   - Creating and revoking keys are audited.
7. **Ownership:** a key belongs to the workspace, not its creator. It keeps working if
   the creator leaves, until it is revoked or expires (owner's choice). Only owners
   create, list and revoke keys.
8. **No CSRF token with a key.** Browsers never attach an `Authorization` header to a
   cross-site request by themselves, which is the attack CSRF tokens prevent.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keys valid for every agent in the workspace | One leaked key would reach every agent; listing agents costs little |
| Charge key runs to the creator's personal budget | Ties a workspace integration to one person's allowance and breaks when they leave |
| Revoke a key when its creator leaves | Integrations would stop without warning; owners revoke explicitly instead |
| bcrypt/argon2 for the secret | Built for low-entropy passwords; a 256-bit random secret gains nothing and every invoke would pay for it |
| A lookup index keyed by the secret's hash | The key ID in the key already locates the record; a hash index adds an item to keep in sync |
| Record `last_used_at` on each invoke | One more write per run; can be added if owners need it |

## Evidence

`tests/db/test_invoke_api.py`:
- any role invokes the live version, not the draft;
- a rollback changes what runs;
- a key reaches only its listed agents (removing that check fails the test, checked
  2026-12-15);
- four kinds of bad key get an identical 401;
- revoked and expired keys stop working;
- a key plus a cookie is refused;
- a key outlives its creator leaving;
- the secret never appears in the list or the audit log.

The cross-tenant suite adds an outsider's own valid key aimed at another workspace's
agent, with and without that workspace's header: both are `404`.

## Consequences

- Programs can call published agents, and owners see each key's spend separately.
- Invoke still runs on the local Strands runner. Task 8's harness runner takes over
  without changing this API.
- A leaked key works until it is revoked or expires. Its damage is limited to the listed
  agents and to its own budget.

## Open uncertainties

- Whether owners need `last_used_at` or per-key usage history beyond the monthly meter.

## Acceptance test

`uv run pytest tests/db/test_invoke_api.py tests/db/test_cross_tenant.py`.
