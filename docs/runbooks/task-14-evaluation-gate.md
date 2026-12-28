# Task 14 runbook: the evaluation gate

Design: [ADR-0015](../adr/0015-evaluation-gate.md). Live results:
[findings-14](../research/task-14/findings-14.md).

No new AWS resources. Quality scores need CloudWatch Transaction Search in the account,
and the backend needs `logs:StartQuery`, `logs:GetQueryResults`, `logs:DescribeLogGroups`
and `bedrock-agentcore:Evaluate` (in dev it runs as an admin user).

## Test cases

```json
PUT /v1/agents/{agent}/test-cases
{"cases": [
  {"name": "reads a page",
   "message": "Fetch https://example.com/ and tell me the page's title.",
   "contains": ["Example Domain"],
   "tools_called": ["fetch"],
   "expect": "Says that the page's title is Example Domain."}
]}
```

| Field | Checked how |
|---|---|
| `contains`, `not_contains` | Text in the answer, ignoring letter case |
| `tools_called`, `tools_not_called` | Operation or built-in tool name, such as `fetch` |
| `expect` | Scored 0 or 1 for information; never blocks |

At most 10 cases; each needs at least one check or `expect`. Then create a version and
publish as usual. Cases use the real tools.

## When a case fails

The deployment ends at `evaluation_failed`. Read why:

```powershell
GET /v1/agents/{agent}/deployments/{deployment}/report
```

Then one of:

- Fix the agent or the case, create a new version and publish it.
- An owner lets it through: `POST .../deployments/{deployment}/override` with
  `{"reason": "..."}`.
- An owner rejects it.

## The report

| Field | Meaning |
|---|---|
| `evaluation.cases[]` | Pass or fail, failures, the start of the answer, tools, cost, score |
| `scores_pending` | Scores arrive about a minute after the gate |
| `runs` | Invocations of this deployment: count, failed, estimated cost |

A score with a `note` instead of a value could not be produced; it changes nothing.

## Cost

A case run costs what a normal run costs, plus 2,000 micro-USD if it has `expect`. The
live test's four cases cost about $0.011.

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t14_product.py run   # about 20 minutes; deletes what it creates
```
