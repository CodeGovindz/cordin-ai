# ADR-0016: The backend's role, and how harnesses are signed in to

- **Status:** Accepted. Supersedes the machine client of ADR-0007 and ADR-0008, and the
  "harnesses accept only JWTs" rule. Extends ADR-0003 and ADR-0010.
- **Date:** 2026-12-28
- **Evidence level:** Validated (offline tests; spike and live tests,
  `docs/research/task-15/findings-15.md`, F115–F121)
- **Related tasks:** Task 15 (part a)

## Context

Every harness accepted every member's token and the machine client's, from any workspace
(F64): one leaked token reached every agent. The backend ran as an IAM user with
`AdministratorAccess`.

## Decision

1. **An agent with per-user connectors** takes the member's token, and its harness requires
   the claim `cordin_workspace` to equal its workspace.
2. **Every other agent's harness has no JWT authorizer,** so only AWS sign-in (SigV4)
   reaches it. Members, API keys and test cases all go through the backend's own identity.
3. **The machine client is removed,** with its secret and resource server.
4. **The claim is added by a pre token generation trigger** from client metadata, which the
   backend sends with `GetTokensFromRefreshToken` when a run needs it. Only a caller with
   the app client's secret can send it.
5. **The backend has its own role,** `cordin-<stage>-backend`: named actions on Cordin's
   resources, the explicit denies of the command APIs and harness updates, and agent roles
   only inside the permissions boundary. The stage's IAM user assumes it to run locally.
6. **Removing a member deletes their long-term memory** in that workspace, by a job written
   with the removal.
7. **Publishing re-resolves API connector servers** and refuses a private address.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| A workspace claim for every agent | Keeps the machine client and its secret |
| Accept the gap | One leaked token reaches every workspace |
| All the member's workspaces in one claim | The trigger would need the membership table, which is local in dev, and the token would reach more |
| An app client per workspace | Cognito limits clients per pool, and each would have a secret |
| Refresh at `/oauth2/token` with client metadata | It does not reach the trigger (F115) |

## Evidence

`docs/research/task-15/findings-15.md`.

## Consequences

- A token reaching a per-user harness works for one workspace, for at most 15 minutes.
- Agents without per-user tools cannot be reached with any token.
- A member's first run of a per-user agent in a workspace takes a refresh (about 1.6 s),
  and so does switching workspaces.
- A refused token is answered with 500, not 401 (F116).
- The pool's trigger runs on every sign-in; if it failed, sign-in would fail.
- A published harness built before this change would be called the wrong way; none
  existed.
- New AWS features the backend uses need a grant in `backend_role.py`.

## Open uncertainties

- `GetTokensFromRefreshToken` for a Google account that is not linked to a password account
  (a linked one works, F121).
- In dev the role limits the running backend, not the machine: the same user's credentials
  that assume it have `AdministratorAccess`.

## Acceptance test

- `backend/tests/db/test_workspace_tokens.py`, `tests/unit/test_compiler.py`,
  `tests/db/test_conversations_api.py`, `test_connectors_api.py`, `test_publish_worker.py`
- `infra/tests/test_backend_stack.py`, `test_auth_stack.py`, `test_pre_token.py`
- Live: `backend/spikes/t15_auth.py`, `t15_product.py`, `t15_member.py`
