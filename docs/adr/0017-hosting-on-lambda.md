# ADR-0017: Hosting on Lambda behind API Gateway

- **Status:** Accepted. Extends ADR-0001, ADR-0009 and ADR-0016.
- **Date:** 2026-12-29
- **Evidence level:** Validated (offline tests; spikes and live test,
  `docs/research/task-15/findings-15.md`, F122–F136)
- **Related tasks:** Task 15 (part b)

## Context

The backend ran only on the owner's machine. Publishing ran on threads inside the web
process. Anyone could create an account. The budget is under $20 a month, and the account
ran 10 Lambda functions at once when this was decided (raised to 1,000 on 2026-12-29).

## Decision

1. **The API** is the FastAPI app on Lambda (arm64, zip) behind the Lambda Web Adapter and
   a regional REST API with response streaming, at `api.cordin.tech`. The REST API's own
   address is disabled, and the stage allows 10 requests a second with a burst of 20.
2. **A worker function** runs publish jobs from an SQS queue, at most two at once. Every
   10 minutes it queues lost or cut-off jobs again, with waits that double up to a day. A
   build or promotion is given up after three starts.
3. **Test cases run at most once.** A case may call a tool that writes, so an interrupted
   evaluation fails closed and the owner publishes again. All of a version's cases must
   finish in 25 minutes.
4. **Time limits:** a streamed run 14 minutes, an answer in one reply 4.5 minutes. A quiet
   stream gets a comment every 30 seconds.
5. **Separate roles.** The API's role runs harnesses and manages connectors; it cannot
   create, change or delete IAM roles or harnesses. Only the worker can. Both keep
   ADR-0016's denies.
6. **One table,** `cordin-<stage>-app`, defined by the CDK: on demand, point-in-time
   recovery, deletion protection. It started empty.
7. **Sign-up by invitation.** A pre sign-up trigger accepts only addresses on the owner's
   list, an SSM SecureString parameter that `scripts/invite.py` edits. `remove` also
   disables the account, signs it out and revokes the API keys it made.
8. **A daily check** for drift and retiring models emails the owner when there is something
   to say. Alarms cover failed functions and jobs that were cut off three times.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Lambda function URL | No request rate limit |
| AWS-generated API address | Changes if the API is recreated, and every redirect address with it |
| Containers on ECS Fargate or App Runner | Cost while idle |
| Publish jobs on threads in the API function | Lambda stops between requests; builds take about 4 minutes |
| Lambda's asynchronous invoke instead of SQS | No way to limit how many workers run |
| Open sign-up | Throwaway accounts could spend the platform's monthly model budget |
| Re-running test cases every day | Costs money and repeats writes |

## Evidence

`docs/research/task-15/findings-15.md`.

## Consequences

- Idle cost stays within the free tiers. API requests cost $3.50 a million; the rate limit
  does not cap a month's bill.
- The first request after idle takes about 6 seconds (F132).
- Closing a connection does not stop a hosted run (F125); the time limit and the budgets
  bound it.
- Executions over the account's concurrency limit get 500, and agents, tool hooks and
  sign-in triggers share that limit. It was 10 at deployment (F135) and is now 1,000.
- Removing an address from the invite list alone does not remove access (F130).
- Linking a Google account with a different address needs that address invited too.
- An interrupted local evaluation now fails as well, instead of running again.
- The daily check scans the table, the only read that crosses workspaces; only the worker
  may.
- Code changes reach AWS only through `scripts/build_lambda.py` and `cdk deploy`.

## Open uncertainties

- The per-user (GitHub) agent has not been run on the hosted API.
- The sweep's recovery of a lost job is tested offline only.

## Acceptance test

- `backend/tests/db/test_hosting.py`, `tests/unit/test_run_limits.py`, `test_sse.py`,
  `test_http_guard.py`, `test_agentcore_client.py`
- `infra/tests/test_hosting_stack.py`, `test_pre_signup.py`, `test_auth_stack.py`
- Live: `backend/spikes/t15b_hosting.py`, `t15b_invite.py`, `t15b_trace.py`, `t15b_live.py`
