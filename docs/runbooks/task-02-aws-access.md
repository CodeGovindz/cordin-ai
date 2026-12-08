# Runbook: AWS access and model check (Task 2)

## Account setup (done 2026-12-03)

| Item | State |
|---|---|
| Account | Your account (`aws sts get-caller-identity`), region `us-east-1` |
| Developer identity | IAM user `cordin-dev` with MFA, policies `AdministratorAccess` (to be narrowed) and `SignInLocalDevelopmentAccess` |
| CLI credentials | `aws login --profile cordin-dev`: short-term, auto-refreshing for up to 12 hours; nothing stored as a key |
| Root access keys | Deleted. `~/.aws/credentials` removed. The `default` profile has no credentials on purpose |
| Budget | `cordin-monthly`, $20/month cost budget. Emails `govindsharma2022btech@jklu.edu.in` when actual spend passes $10 or $20, or forecast passes $20 |

Budget emails go straight to the address (no SNS topic, so there is no subscription to
confirm). AWS evaluates budgets a few times a day, so alerts can lag spend by hours.
They are a backstop, not a hard cap; per-run limits in our code are the real control.

## Daily use

```powershell
aws login --profile cordin-dev          # when the session has expired (browser sign-in)
$env:AWS_PROFILE = "cordin-dev"         # once per PowerShell window
aws sts get-caller-identity             # should show user/cordin-dev
```

A command without the profile fails with `NoCredentials`. That is intended: nothing runs
as root by accident.

The backend depends on `boto3[crt]`; the CRT extra is required for botocore to read
`aws login` sessions.

## Model IDs vs inference profile IDs

| Kind | Example | Use |
|---|---|---|
| Base model ID | `amazon.nova-micro-v1:0` | Identifies the model. Some models reject on-demand calls with it |
| Cross-region inference profile ID | `us.amazon.nova-micro-v1:0` | What we pass as `modelId`. Routes within US regions |
| Global inference profile ID | `global.anthropic.claude-haiku-4-5-20251001-v1:0` | Routes across all commercial regions; a data-residency decision |

IAM policies for a profile need **both** the profile ARN
(`arn:aws:bedrock:<region>:<account>:inference-profile/<id>`) and the foundation model ARN
with a wildcard region (`arn:aws:bedrock:*::foundation-model/<model-id>`). This matters in
Task 8 when the harness execution role is scoped down.

Anthropic models need a one-time use-case form (Bedrock console playground or the
`PutUseCaseForModelAccess` API) before the first call.

List current profiles: `aws bedrock list-inference-profiles --region us-east-1`.

## Deep health check

`GET /health/deep` sends one Converse request (`maxTokens` = 16) to
`CORDIN_HEALTH_MODEL_ID` (default `us.amazon.nova-micro-v1:0`) and reports reachability,
latency and token usage. It returns 503 with the AWS error code when the model fails.
It is not mounted when `CORDIN_ENV=prod` until Task 5 adds an admin role.

```powershell
$env:AWS_PROFILE = "cordin-dev"
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
curl.exe -i http://127.0.0.1:8000/health/deep
# 200 {"status":"ok","model":{"model_id":"us.amazon.nova-micro-v1:0","reachable":true,...}}
```

## Live test (costs a fraction of a cent)

```powershell
$env:AWS_PROFILE = "cordin-dev"; uv run pytest -m aws
```

Offline tests never read `~/.aws` or `AWS_*` variables (see `tests/conftest.py`), so they
behave the same on every machine and in CI.
