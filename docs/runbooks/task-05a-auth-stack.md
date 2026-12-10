# Task 5a runbook: AuthStack (Cognito) with CDK

Infrastructure lives in `infra/`, a separate uv project (Python 3.12). The CDK CLI is
pinned in `infra/package.json` and always run with `npx cdk` from `infra/`.

## First-time setup

```powershell
cd infra
$env:UV_LINK_MODE = "copy"
uv sync
npm ci
aws login --profile cordin-dev
npx cdk bootstrap --profile cordin-dev --termination-protection   # once per account/region
```

Bootstrap created the `CDKToolkit` stack in us-east-1 (2026-12-09) with termination
protection on. Its CloudFormation execution role has administrator rights (CDK default),
which is acceptable while only the owner deploys. Narrow it with
`--cloudformation-execution-policies` before CI or anyone else deploys. Never delete
`CDKToolkit`.

## Check and deploy

```powershell
uv run ruff format --check . ; uv run ruff check . ; uv run mypy ; uv run pytest
npx cdk diff cordin-dev-auth --profile cordin-dev     # always read this first
npx cdk deploy cordin-dev-auth --profile cordin-dev
```

`pytest` synthesizes the app. An unacknowledged cdk-nag finding fails synthesis and the
test. Acknowledgments live next to the construct, each with a reason
(`cdk.Validations.of(construct).acknowledge(...)`, the cdk-nag 3 API).

## What the stack holds (`cordin-dev-auth`)

| Resource | Settings that matter |
|---|---|
| User pool `cordin-dev` | Essentials; email sign-in; open sign-up with email code; `email` **not required** (R2c F19); passwords 12+ with all character classes; optional TOTP MFA, no SMS; recovery by email only; Cognito's built-in sender (50 emails a day) |
| Domain `cordin-dev-auth` | Managed Login v2: `https://cordin-dev-auth.auth.us-east-1.amazoncognito.com` |
| Resource server `cordin-gateway` | Scope `invoke`; every login requests it (R2b F11) |
| App client `cordin-bff` | Confidential; code flow only; Cognito accounts only (Google in 5c); access and ID tokens 15 min; refresh 7 days with rotation (30 s grace); revocation on; writes only `email`, `name` |
| Managed Login branding | Cognito defaults, for `cordin-bff` |

Outputs: `UserPoolId`, `BffClientId`, `AuthBaseUrl`, `IssuerUrl`. The client secret is
not an output. The backend reads it from Cognito at startup (`DescribeUserPoolClient`), so
it never goes through files, environment variables or logs.

## Findings from deploying

1. **`ALLOW_REFRESH_TOKEN_AUTH` is rejected on clients with refresh token rotation.**
   First deploy failed with `InvalidRequest` and rolled back cleanly. With rotation, the
   BFF refreshes at `/oauth2/token` with the `refresh_token` grant.
2. **An empty `ExplicitAuthFlows` does not disable sign-in APIs.** Cognito treats empty
   as its defaults. A live probe after the second deploy got `USER_SRP_AUTH` accepted.
   Cognito has no "none" value, so the client now allows only `ALLOW_CUSTOM_AUTH`, which
   cannot run because the pool has no custom-auth challenge triggers (a template test
   keeps it so).
3. **Probe after the fix** (live client): `USER_SRP_AUTH`, `USER_PASSWORD_AUTH` and
   `USER_AUTH` return "not enabled for the client". `CUSTOM_AUTH` returns "Custom auth
   lambda trigger is not configured". `REFRESH_TOKEN_AUTH` returns "Invalid Refresh Token"
   for a fake token. Whether rotation blocks it for a real token is tested in Task 5b.

## Teardown

```powershell
npx cdk destroy cordin-dev-auth --profile cordin-dev
```

The dev pool has no deletion protection and is deleted with the stack, with all its users.
Stages holding real users set `protect_user_pool=True` (retained pool, deletion and
termination protection).
