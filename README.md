# Cordin AI

A governed platform for building, testing, approving, publishing and rolling back AI
agents, with per-user delegated credentials and policy-enforced tools. API-first; a web
UI comes later.

## Status

| Stage | Task | State |
|---|---|---|
| A | Task 1: repo, tooling, health endpoint | Done |
| A | Task 2: AWS account safety and model access | Done |
| A | R1: harness deployment and model spike | Runs done; waiting on idle-cost data |
| B | Task 3: domain model and agents CRUD API | Done |
| B | Task 4: runner, local Strands, streaming test chat | Done |
| A | R5: competitor mechanics matrix | Planned |

See [docs/plan.md](docs/plan.md) for every task and [docs/architecture.md](docs/architecture.md)
for the design and decision register.

## Repository layout

```
backend/   FastAPI service (Python 3.12, uv)
infra/     AWS CDK stacks (added as tasks need them)
docs/      architecture, plan, ADRs, runbooks, research
```

## Quick start

```powershell
cd backend
uv sync
uv run pytest
uv run uvicorn cordin.main:create_app --factory --no-access-log
```

Details: [docs/runbooks/task-01-local-api.md](docs/runbooks/task-01-local-api.md).

## Engineering rules

- Every bug starts with a failing test; fix the root cause, not the symptom.
- An unvalidated decision blocks dependent work until its spike passes.
- Tests that spend AWS money are marked `@pytest.mark.aws` and never run in CI.
- Secrets never go in code, environment variables, DynamoDB or logs.
