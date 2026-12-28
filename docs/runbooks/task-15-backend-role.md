# Task 15 runbook: the backend's role and harness sign-in

Design: [ADR-0016](../adr/0016-backend-role-and-harness-sign-in.md). Live results:
[findings-15](../research/task-15/findings-15.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-auth cordin-dev-backend --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-auth cordin-dev-backend --exclusively --profile cordin-dev
```

Deploying `cordin-dev-auth` rewrites the user pool's settings from the template. Check for
changes made outside CDK first: `npx cdk drift cordin-dev-auth`.

## Run the backend as its role

Once, add a profile that assumes it with your sign-in (no credentials are copied):

```powershell
$arn = aws cloudformation describe-stacks --stack-name cordin-dev-backend --profile cordin-dev `
  --query "Stacks[0].Outputs[?OutputKey=='BackendRoleArn'].OutputValue" --output text
aws configure set role_arn $arn --profile cordin-dev-backend
aws configure set source_profile cordin-dev --profile cordin-dev-backend
aws configure set region us-east-1 --profile cordin-dev-backend
```

Then, in the shell that runs the backend, set the settings with your own profile and switch:

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python scripts/auth_env.py --agentcore | Invoke-Expression
$env:AWS_PROFILE = "cordin-dev-backend"
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

## When AWS refuses a call

The log names the action and resource. Add that one grant to
`infra/cordin_infra/backend_role.py` with a test, show the diff, and deploy
`cordin-dev-backend`. Do not switch back to your own profile.

## Live tests

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t15_product.py run    # about 20 minutes; deletes what it creates
uv run python spikes/t15_member.py run     # asks you to sign in at localhost:8000
```

Live tests from Tasks 8 to 10d call harnesses with the removed machine client and no longer
run; they stay as records.
