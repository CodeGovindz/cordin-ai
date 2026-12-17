# ADR-0009: The compiler and publishing to AgentCore

- **Status:** Accepted
- **Date:** 2026-12-17
- **Evidence level:** Validated (`tests/unit/test_compiler.py`,
  `test_agentcore_builder.py`, `tests/db/test_publish_worker.py`,
  `test_invoke_harness.py`; live: `docs/research/task-09/findings-9.md`)
- **Related tasks:** Task 9; ADR-0002 (endpoints, rollback), ADR-0005 (lifecycle),
  ADR-0008 (runner); Task 15 (production worker, backend role)

## Context

Publishing must build each agent version on AgentCore Harness (about 4 minutes per
build) without blocking requests, survive a backend restart mid-build, keep rollback
instant, and never give an agent more than its own model and logs. The account allows
`DEFAULT` plus **two** named endpoints per agent: quota L-9B442722 is 3 including
`DEFAULT`, and the request for 11 is still open. ADR-0002 assumed three named endpoints.

## Decision

1. **Pure compiler** (`domain/compiler.py`): an agent version and a context (harness
   name, role, authorizer) give the exact `CreateHarness`/`UpdateHarness` request.
   - `allowedTools` is always sent, `[]` without tools (Task 8 F32).
   - Limits are explicit; memory is off; sessions idle out after 60 s.
   - Updates send every field, with `optionalValue` wrappers, so nothing is inherited.
   - The manifest records the request's SHA-256 (without the idempotency token).
2. **Endpoint slots** (owner's choice a): `slot_a` and `slot_b`.
   - A new version is built on `DEFAULT`, which never serves published traffic.
   - After approval, the deployment is `promoting`: the slot that is not live is pointed
     at the new version (another endpoint build), then the pointer flips. The old live
     becomes previous on its own slot.
   - Promotion reuses `previous`'s slot, so approving releases `previous` (retired) and
     rollback is unavailable until the promotion finishes (about 4 minutes). While a
     version waits for review, `previous` stays and rollback works.
   - When the quota rises, a dedicated `candidate` slot can replace this.
3. **Durable jobs** (owner's choice a): BUILD, PROMOTE and CLEANUP jobs live in one
   `JOBS` partition, each written in the same transaction as the state change that needs
   it and deleted in the one that completes it.
   - `BackgroundJobRunner` runs them on two worker threads in the backend, with a
     two-minute lease per job, renewed while it polls, so two processes never work on
     one job. On start it resumes every unfinished job.
   - `InlineJobRunner` runs jobs within the request (tests, local builder).
   - Every AWS call is safe to repeat: names derive from the agent ID (a resumed build
     finds what an interrupted one made), and creates and updates carry idempotency
     tokens derived from the deployment.
4. **One execution role per agent** under `/cordin/<stage>/agents/`, with the permissions
   boundary from the `cordin-<stage>-agents` stack (CDK). The role's own policy allows
   the models of the new, live and previous versions (they share the role), the agent's
   log groups and workload token. The trust policy allows only AgentCore in this account.
5. **IAM eventual consistency** (F34): "Role validation failed", whether returned by
   `CreateHarness` or reported as `CREATE_FAILED`, is retried up to 5 times with waits of
   15–60 s. No other error is retried.
6. **Log groups** get 7-day retention after each build and promotion.
7. **Invoke** runs a deployment built by `AgentCoreBuilder` on the harness runner at its
   slot; versions built by `LocalBuilder` still run locally. The bearer token is fetched
   before anything is reserved (ADR-0008).
8. **Deleting an agent** writes a CLEANUP job: endpoints, harness, role, log groups.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Build onto the spare slot before approval (owner's option b) | Approval would flip at once, but rollback would be impossible for as long as review takes |
| Step Functions for builds now (owner's option b) | More infrastructure and code today; the job table already gives durability. Revisit in Task 15 |
| One shared execution role for all agents | One agent's shell would hold credentials valid for every agent's logs (R2a F3) |
| Fixed sleep after creating a role | Waits even when IAM is ready, and still fails when it is slower |
| Find interrupted work by scanning deployments | The design has no scans; the JOBS partition lists exactly the unfinished work |

## Evidence

- Offline:
  - the exact create request;
  - update wrappers;
  - a hash that ignores the idempotency token;
  - names and tokens that match the API patterns;
  - role and trust policies;
  - the builder's create, update, find-by-name resume, both role retry forms and their
    limit, promotion create-then-update, and repeatable cleanup;
  - alternating slots;
  - `previous` released during promotion, with rollback refused meanwhile;
  - a failed promotion keeps `live`;
  - the worker resumes parked jobs and respects another worker's lease;
  - invoke picks the live slot and the right token, and follows a rollback.
- Mutation checks (2026-12-17), each caught: dropping `allowedTools` (3 failures),
  keeping `previous` during promotion (1), always using one slot (2), running harness
  deployments locally (3).
- Live: [findings-9.md](../research/task-09/findings-9.md). **Gate 3: v1 restored
  11.6 s after rolling back a bad v2**; the pointer flip took 0.02 s.

## Consequences

- A publish takes about 8 minutes; with approval required, about 4 of them come after
  approval.
- Deleting an agent frees its AWS resources about 8 minutes later.
- The backend's own AWS identity must be able to create roles under the agent path with
  the boundary attached, and pass them to AgentCore. Task 15 writes that policy, with
  conditions on the path and boundary.
- Each agent holds one of 100 harnesses allowed per account until quota L-F4575653 is
  raised.

## Open uncertainties

- Log groups created by a first run on an endpoint keep the default retention until the
  next build (F37). Task 15.
- Cost Explorer check of the live run.

## Acceptance test

`uv run pytest tests/unit/test_compiler.py tests/unit/test_agentcore_builder.py
tests/db/test_publish_worker.py tests/db/test_invoke_harness.py`; live:
`uv run python spikes/t9_publish.py run` (cents; leaves nothing behind).
