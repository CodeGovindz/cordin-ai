# Task 10d runbook: security baseline

Design: [ADR-0010](../adr/0010-security-baseline.md). Live results:
[findings-10d](../research/task-10d/findings-10d.md). Threat model:
[threat-model](../security/threat-model.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-backend cordin-dev-tool-filter cordin-dev-user-tools --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-backend cordin-dev-tool-filter cordin-dev-user-tools --exclusively --profile cordin-dev
```

Check the backend's identity is denied the command APIs and harness updates:

```powershell
$arn = aws iam get-user --user-name cordin-dev --profile cordin-dev --query User.Arn --output text
aws iam simulate-principal-policy --policy-source-arn $arn --action-names bedrock-agentcore:InvokeAgentRuntimeCommand bedrock-agentcore:InvokeAgentRuntimeCommandShell bedrock-agentcore:UpdateHarness bedrock-agentcore:UpdateAgentRuntime bedrock-agentcore:InvokeHarness --profile cordin-dev --query "EvaluationResults[].[EvalActionName,EvalDecision]" --output table
```

The command APIs and both updates must show `explicitDeny`, and `InvokeHarness` must show
`allowed`.

A change to the per-user gateway's Cedar policy can refuse valid GitHub calls for a few
minutes after it is applied (F67). Wait about 4 minutes before testing.

## What changed for API clients

- Bodies over 256 KB get `413 request_too_large`.
- Every response carries security headers and `Cache-Control: no-store`.
- Deployment `manifest` objects have no `*_arn` fields. Drift findings name resources,
  not ARNs.

## What exists in AWS

| Resource | Name |
|---|---|
| Stack | `cordin-dev-backend` |
| Managed policy (attached to user `cordin-dev`) | `cordin-dev-backend-denies` |

Idle cost: nothing.

## CI

Both jobs run `pip-audit==2.10.1` on their `uv.lock` (exported with hashes). The infra
job also runs `npm audit --audit-level=low`. A new advisory fails CI. Upgrade the package
in the lockfile, or, if no fix exists yet, record why in the PR before ignoring the ID.

## Live test

Members A and B sign in in a browser against the local backend (DynamoDB Local on port
8001). In `backend`:

```powershell
$env:AWS_PROFILE = 'cordin-dev'
.\.venv\Scripts\python.exe scripts\auth_env.py --agentcore | Out-String | Invoke-Expression
$env:CORDIN_DYNAMODB_ENDPOINT_URL = 'http://127.0.0.1:8001'
.\.venv\Scripts\python.exe spikes\t10d_security.py setup            # about 9 minutes
.\.venv\Scripts\python.exe spikes\t10d_security.py probe
.\.venv\Scripts\python.exe spikes\t10d_security.py claims --label after
.\.venv\Scripts\python.exe spikes\t10d_security.py teardown         # about 9 minutes
```

`claims` needs only member A and no agent: the exchanged token must list the GitHub
tools, and the client-credentials token must list none.
