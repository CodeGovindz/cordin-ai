# Task 9 runbook: publishing agents to AgentCore

Design: [ADR-0009](../adr/0009-compiler-and-publishing.md). The API is unchanged from
[task-07a-publishing.md](task-07a-publishing.md); what changes is that a publish now
builds a real harness and takes minutes.

## Turn it on

The `cordin-dev-agents` stack (permissions boundary) must be deployed:

```powershell
cd infra; npx cdk deploy cordin-dev-agents --profile cordin-dev
```

Then start the backend with real publishing:

```powershell
$env:AWS_PROFILE = "cordin-dev"
uv run python scripts/auth_env.py --agentcore | Invoke-Expression
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

Without `--agentcore` (`CORDIN_PUBLISH_TARGET=local`), publishing completes at once and
published versions run on the local runner, as in Task 7.

## What a publish does

| State | What happens in AWS | About |
|---|---|---|
| `building` | First publish: create the agent's role (inside the boundary). Every publish: create a new harness for this deployment | 4 min |
| `awaiting_approval` | Nothing; waits for an owner (only if the workspace requires approval). The new harness can be tried | |
| `promoting` | Check the harness is still as built. Rollback still works | seconds |
| `live` | The pointer flips; the old live becomes `previous`. Older harnesses are deleted | instant |

`POST /v1/agents/{id}/deployments` returns `202` with `state: building`; poll
`GET /v1/agents/{id}/deployments/{dep}`. A failed build or promotion ends in
`build_failed`, and `live` keeps serving. Retry by publishing again.

## Rollback

`POST /v1/agents/{id}/rollback` flips the pointer between the live and previous harnesses. Measured: 0.02 s
for the flip, and the first answer from the restored version 11.6 s later (Task 9,
acceptance gate 3).

## If the backend stops mid-publish

Unfinished work is in the `JOBS` partition. The next start resumes it: each step is safe
to repeat. A job held by another running backend is left alone (two-minute lease).

## Deleting a published agent

Owners only. The agent's records go at once. A background job deletes the harnesses,
role and log groups, which takes about 4 minutes.

## What each agent gets in AWS

| Resource | Name |
|---|---|
| Harnesses | `cordin_dev_<16 hex of the agent ID>_<8 hex of the deployment ID>`: live, previous, and the candidate. Called on `DEFAULT` |
| Execution role | `/cordin/dev/agents/cordin-dev-agent-<24 hex>`, boundary `cordin-dev-agent-boundary` |
| Log groups | `/aws/bedrock-agentcore/runtimes/harness_<harness name>-*`, 7-day retention |

Idle harnesses cost nothing (ADR-0002). The account allows 100, so about 50 published
agents. Do not edit a harness in AWS: users get the edit at once. Publish instead. The
`cordin-dev` user is denied `UpdateHarness` and `UpdateAgentRuntime`
(`cordin-dev-backend` stack).

## Live check

`uv run python spikes/t9b_publish.py run` publishes three versions, approves, rolls back,
checks drift and deletes everything (about 20 minutes, cents). If it is interrupted,
delete its harnesses, role and log groups by hand.
