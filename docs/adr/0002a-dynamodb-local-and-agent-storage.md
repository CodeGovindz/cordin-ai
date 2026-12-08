# ADR-0002a: DynamoDB Local without Docker, and agent draft storage

- **Status:** Accepted
- **Date:** 2026-12-08
- **Evidence level:** Validated (`backend/tests/db/`, `backend/tests/unit/test_dev_guards.py`)
- **Related tasks:** Task 3

## Context

Agent drafts live in one DynamoDB table (single-table design). Tests need a real
DynamoDB engine for conditional writes, pagination and concurrency. The owner did not want
Docker on the development laptop.

## Decision

**Local engine.** Run AWS's official DynamoDB Local v3 as a plain JAR on Java 17+.
`scripts/dynamodb_local.py` downloads the archive to a per-user cache outside the repo,
checks the SHA-256 that AWS publishes next to it, rejects archive entries that would extract
outside the cache, and runs it in memory. A pytest session fixture starts one instance on a
free port only when a test needs it (about 6 s), so unit tests stay Java-free. CI uses
`actions/setup-java` and caches the download. The process writes its output to a log file;
an unread pipe would eventually fill and block it.

**Table layout.** `PK = TENANT#<tenant>`, `SK = AGENT#<agent_id>`. Keys are always built
from the caller's tenant; reads are GetItem or a Query on one partition; there are no scans.
List cursors carry only an agent ID and the tenant part of the key is rebuilt server-side,
so a forged cursor cannot move a query into another tenant's partition.

**Concurrency.** Each agent has a `revision`. Responses carry `ETag: "<revision>"`; `PUT`
requires `If-Match`. Missing → 428 Precondition Required. Stale → 412 Precondition Failed.
The write is a DynamoDB conditional update, and `ReturnValuesOnConditionCheckFailure=ALL_OLD`
tells "no such agent" (404) apart from "changed by someone else" (412) in one round trip.

**Spec shape.** `AgentSpec` (name, description, instructions, `ModelRef`, limits) with
`extra="forbid"` throughout. `ModelRef` has typed, bounded parameters only; there is no
pass-through parameter bag. Models must be `supported` in the tested capability registry
(`domain/models.py`), seeded from R1.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| DynamoDB Local in Docker | Owner declined Docker (laptop resources). |
| moto (in-process fake) | Third-party re-implementation; we want AWS's own emulator for condition and pagination semantics. |
| Real DynamoDB only | Slower, costs money, needs credentials in CI. Kept as a few future `@aws` tests. |
| 409 Conflict for stale updates | The plan said 409. HTTP defines 412 for a failed `If-Match` precondition and 428 for a missing one; using the standard lets clients rely on generic HTTP behaviour. |
| Tool and knowledge reference fields now | Nothing to reference or validate until Tasks 10 and 12. Optional fields can be added later without breaking stored specs; `schema_version` covers breaking changes. |

## Evidence

- 8 threads updating from the same revision: exactly one succeeds
  (`test_concurrent_writers_exactly_one_wins`).
- Hypothesis generates random agent ownership across 3 tenants and random page sizes; every
  list, get, replace and delete sees only the caller's agents
  (`test_tenants_only_ever_see_their_own_agents`).
- Findings while building: AWS publishes DynamoDB Local v3 only as `.zip`. The v3 `.tar.gz`
  URL returns 403 even though a checksum file for it exists.

## Consequences

- Java 17+ is a development dependency. The checksum comes from the same origin as the
  archive, so it detects corruption, not a compromised origin.
- "latest" is not pinned upstream; CI pins whatever the cache holds until the installer
  script changes.
- Listing is ordered by agent ID (random), not creation time. A time-ordered index can be
  added if the UI needs it.

## Open uncertainties

- DynamoDB Local's fidelity for features we have not used yet (transactions, TTL).

## Acceptance test

`backend/tests/db/test_agent_repository.py`, `test_agents_api.py`, `test_tenant_isolation.py`,
`backend/tests/unit/test_agent_spec.py`, `backend/tests/unit/test_dev_guards.py`.
