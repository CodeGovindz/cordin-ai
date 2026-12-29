# Task 15b runbook: the hosted backend

Design: [ADR-0017](../adr/0017-hosting-on-lambda.md). Live results:
[findings-15](../research/task-15/findings-15.md).

## Deploy a change

```powershell
$env:AWS_PROFILE = "cordin-dev"
cd backend
uv run python scripts/build_lambda.py     # the zip both functions run
cd ..\infra
npx cdk diff cordin-dev-app --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-app --exclusively --profile cordin-dev
```

Other stacks publish values that `cordin-dev-app` reads. After changing one of them, run
`npx cdk diff` with no stack name and deploy what it lists.

## First deployment

1. `cdk deploy cordin-dev-certificate`. It waits for a DNS record. Read it with
   `aws acm describe-certificate` (field `ResourceRecord`) and add it at the registrar as a
   CNAME. Keep the record: AWS renews the certificate with it.
2. Deploy the other stacks. From now on only invited addresses can sign up.
3. Invite yourself (below).
4. `cdk deploy cordin-dev-app`. Add a CNAME for `api` to the `DnsTarget` output. The
   domain may answer 403 for a few minutes.
5. Subscribe to the alerts, then click the link in the email:

   ```powershell
   $topic = aws sns list-topics --query "Topics[?ends_with(TopicArn,':cordin-dev-alerts')].TopicArn | [0]" --output text
   aws sns subscribe --topic-arn $topic --protocol email --notification-endpoint you@example.com
   ```

## Who may sign up

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python scripts/invite.py add someone@example.com
uv run python scripts/invite.py list
uv run python scripts/invite.py remove someone@example.com   # also disables their account
```

Existing accounts keep working whether or not their address is on the list.

## When something is wrong

| Symptom | Where to look |
|---|---|
| Alarm email | CloudWatch Logs: `/aws/lambda/cordin-dev-api` or `-worker` |
| A deployment stays `building` | The worker's log. The sweep queues the job again within 10 minutes |
| Messages in `cordin-dev-jobs-failed` | A job's function was cut off three times; the log names the job |
| 500 under load | Throttles on the API function: the account's concurrency limit |
| "Sign-up is by invitation only" | `invite.py list`; a password sign-up and Google are both checked |

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python -u spikes/t15b_live.py run    # about 20 minutes; deletes what it creates
```

It writes a test session into the hosted table, so it needs the owner's AWS access. It
waits for every harness in the account to be gone, so run it when no agent of your own is
published.
