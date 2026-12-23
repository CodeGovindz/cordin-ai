# Task 10c runbook: response filtering and the kill switch

Design: [ADR-0004c](../adr/0004c-tool-policies-and-response-filtering.md). Live results:
[findings-10c](../research/task-10c/findings-10c.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-tool-filter cordin-dev-tools cordin-dev-user-tools --profile cordin-dev
npx cdk deploy cordin-dev-tool-filter cordin-dev-tools cordin-dev-user-tools --profile cordin-dev
```

The two gateways are updated in place. Check both have the interceptor:

```powershell
aws bedrock-agentcore-control get-gateway --gateway-identifier <gateway id> --profile cordin-dev --query interceptorConfigurations
```

Every tool call depends on the filter Lambda: if it fails, tool calls fail. Its log
group is `/aws/lambda/cordin-dev-tool-filter` (7 days). "tool result withheld" means a
schema lookup failed and the model got an error result instead.

## Response filtering

- An operation whose 2xx response declares a JSON schema returns only the declared
  fields. In the API, `operations[].trimmed` is `true` for it.
- An operation without one returns its whole result up to 20 KB. The revision's
  `warnings` list it.
- Every result is capped at 20,000 bytes and ends with `[Cordin: response cut at …]`
  when cut.
- Uploads are refused with 422 if a response uses a media type other than
  `application/json`, `application/xml`, `multipart/form-data` or
  `application/x-www-form-urlencoded` (the gateway would fail the target).

## Workspace kill switch (owners)

| Request | Effect |
|---|---|
| `PUT /v1/workspaces/{ws}/connectors/{id}/block` `{"operations": ["refundOrder"]}` | stops those operations in every revision and version |
| `PUT …/block` `{}` | stops every operation, including later revisions |
| `DELETE …/block` | removes the block |

It applies in about 10 s. Agents then no longer see the tool. The connector shows
`blocked_all` and `blocked_operations`. Each change is in the audit log.

## Catalog kill switch (platform owner)

Stops a catalog operation for every workspace at once:

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python scripts/block_catalog_operation.py github getIssue listRepositoryIssues
uv run python scripts/block_catalog_operation.py github --all
uv run python scripts/block_catalog_operation.py github --unblock
```

## Known limits

- **Baggage:** shared connector APIs receive a `Baggage` header with the AWS account ID
  and the agent's runtime ARN. It cannot be removed (F55). Tell connector owners.
- **Revoked GitHub grants:** if a member revokes Cordin on GitHub, their GitHub calls
  fail with "An internal error occurred" and no consent link is offered; the portal
  still shows them as Connected (F57). There is no member-side fix yet (Task 10c2).

## What exists in AWS

| Resource | Name |
|---|---|
| Lambda and role | `cordin-dev-tool-filter` |
| Log group | `/aws/lambda/cordin-dev-tool-filter` |
| Kill-switch policies (when used) | `block_<24 hex>` on the tool gateway's engine, `block_catalog_<id>` on the per-user gateway's |
| Catalog target | `githubv2` (`githubv1` deleted) |

Idle cost: nothing.

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t10c_policies.py run       # about 20 minutes
uv run python spikes/t10c_policies.py teardown  # only after an interrupted run
```

It uses public test APIs (httpbin.org, jsonplaceholder.typicode.com) with no secrets.
