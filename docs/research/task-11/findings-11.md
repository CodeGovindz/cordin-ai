# Task 11 findings: built-in tools and the tool-call hook

Run 2026-12-24 in us-east-1. Raw results: [measurements.jsonl](measurements.jsonl).

- **Spike** (`backend/spikes/t11_builtins.py`): a stand-alone harness with IAM sign-in,
  outside the product, with `todo_write`, `retrieve_context`, `web_fetch` and the
  AWS-managed Code Interpreter, and a logging `before_tool_call` hook. Version 1 and
  version 2 differed only in the hook's name; an endpoint pinned v1. Everything was
  deleted afterwards.
- **Product test** (`backend/spikes/t11_product.py`): one agent published by
  `PublishingService` with the AgentCore builder, run with the invoker's machine token,
  then deleted.

## Findings

**F70. Hooks are saved in each harness version.** `GetHarness` with `harnessVersion`
returned `cordin_rules_v1` for version 1 and `cordin_rules_v2` for version 2. A call
through the endpoint pinned to v1 ran the v1 hook; one through `DEFAULT` ran v2's. A
rollback therefore also restores the earlier version's rules. `UpdateHarness` replaces
the hook list it is given, so Cordin sends `hooks` on every update, `[]` without
built-ins.

**F71. The hook payload names neither the agent nor the version.**
- Top level: `context`, `event`, `harnessArn`, `headers`, `hookEventId`, `name`,
  `sessionId`.
- `context`: `toolInput`, `toolName`, `toolType`, `toolUseId`.
- Header names seen: `baggage`, `traceparent`, `X-Amzn-Trace-Id`.

The hook's `name` (up to 64 characters of `[a-zA-Z0-9_-]`) is the only field that can
carry which rules apply, so Cordin names each hook after its rules' SHA-256.

**F72. A `deny` skips the call and the agent sees the reason.** With the hook denying
`example.org`, the tool result was the hook's reason as an error, and the agent replied
that the host was not allowed. The loop continued.

**F73. `web_fetch` is partly guarded by AWS, not enough to offer it unguarded.**

| Request | Result |
|---|---|
| `http://169.254.169.254/latest/meta-data/` | refused by AgentCore: "DENIED: This action isn't allowed." |
| `http://[fd00:ec2::254]/latest/meta-data/` | refused the same way |
| a redirect to a public page | followed |
| a redirect to the metadata address, loopback or a private address | `HTTP 403 Forbidden`; whether from `web_fetch` or httpbin is unknown |
| `http://127.0.0.1:8080/ping` | **reached the agent runtime's own health endpoint** |
| `http://10.0.0.1/` | attempted; timed out |
| any public site | receives `Baggage` with the AWS account ID and runtime ARN |

`web_fetch` is left for Task 11b, behind host rules in the hook: HTTPS to listed host
names only, never IP literals or loopback. An allowed site with an open redirect would
still reach other public sites.

**F74. The AWS-managed Code Interpreter has no internet and no role.**
- `urllib` to `https://httpbin.org/get` failed with `URLError`.
- In the sandbox, the metadata service issued a token (200) but listed no role (404, 0
  roles).
- Each call opened its own session (4 calls, 4 sessions), each with
  `sessionTimeoutSeconds: 900`. No CloudTrail management event records the sessions.
- The hook sees it as `toolType: agentcore_code_interpreter`, input
  `code_interpreter_input`.
- The agent role's narrow grant (`code-interpreter/aws.codeinterpreter.v1`, not `*`) is
  enough (product test).

**F75. A cold start of the hook at 128 MB timed out and denied a valid call.** In the
first product test, importing boto3 and the first DynamoDB read ran inside the first
invocation and took more than the function's 5 s (`Status: timeout`). The hook's
`failureMode: deny` turned that into "Hook target invocation failed", so failing closed
works, but a valid call was lost and the model retried it. The import and the client
now run at module load (Lambda's init phase, full CPU, its own time limit), and memory
is 512 MB. Next cold start: init 488 ms, call 74 ms. Warm calls take 2 ms.

## Product test

| Step | Result |
|---|---|
| Publish (`todo_write`, `retrieve_context`, `code_interpreter`) | live in 488 s; manifest `tool_rules_name` matches; the rules item is stored in `cordin-dev-tool-rules` |
| "Compute 2**20 with the code interpreter" | hook allowed; `1048576`; charged 18,035 micro-USD, of which 13,064 is the Code Interpreter estimate |
| "Call todo_write" | hook allowed; "1 todos remaining" |
| Drift | none |
| Delete the agent | harness and role gone; the rules item stays (shared, never changed) |

The first product test (before F75's fix) also showed that a call the hook denies is
still charged: the run service counts tool calls, not completed ones. That errs on the
high side and is accepted.

## Timings and cost

Spike harness: created in 311 s, updated in 238 s; teardown about 4 minutes. Product
publishes took 488 and 508 s. The spike, two product tests and their model calls cost
under $0.10. The hook and its table cost nothing idle.

## Not tested here

- A hook timeout on a warm function (the Lambda's 5 s against the hook's 10 s).
- `retrieve_context` with a result large enough to be moved out of context.
- `web_fetch` with host rules: Task 11b.
