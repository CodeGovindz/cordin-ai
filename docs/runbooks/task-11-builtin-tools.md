# Task 11 runbook: built-in tools

Design: [ADR-0011](../adr/0011-builtin-tools-and-tool-hook.md). Live results:
[findings-11](../research/task-11/findings-11.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-tool-hook cordin-dev-agents --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-tool-hook cordin-dev-agents --exclusively --profile cordin-dev
```

The backend needs `CORDIN_TOOL_HOOK_ARN` and `CORDIN_TOOL_RULES_TABLE`. `scripts/auth_env.py
--agentcore` sets both from the stack's outputs, once the stack exists. Without them,
publishing a version with built-in tools fails its build ("no tool hook is configured").

## Using them

In an agent's spec:

```json
"builtin_tools": ["todo_write", "retrieve_context", "code_interpreter"]
```

| Tool | What the agent can do |
|---|---|
| `todo_write` | keep and update a task list during a run |
| `retrieve_context` | move tool results over about 1,500 tokens out of its context, and fetch them when needed |
| `code_interpreter` | run Python, JavaScript or TypeScript in AWS's sandbox (no internet, no AWS role) |

Like connector tools, they run only in published versions. Test chat on a draft runs
without them. `shell`, file tools, `subagent`, Browser and `web_fetch` are refused at
validation. To read web pages, use a
[web connector](task-11b-web-connectors.md).

**Cost:** each Code Interpreter call is charged an estimated $0.013 to the workspace
budget. A run reserves one call per model step (`limits.max_iterations`) before it
starts, so a low budget can refuse such an agent while plainer agents still run.

## What exists in AWS

| Resource | Name |
|---|---|
| Hook Lambda (512 MB, 5 s) and role | `cordin-dev-tool-hook` |
| Rules table (retained if the stack is deleted) | `cordin-dev-tool-rules` |
| Log group (7 days) | `/aws/lambda/cordin-dev-tool-hook` |

Idle cost: nothing.

Log lines: `tool call allow` or `tool call deny`, with the rules name, tool type and tool
name, never the tool's input. A denied call returns "Cordin: this tool is not enabled for
this agent version." to the agent. "Hook target invocation failed" means the Lambda
failed or timed out, and the call was denied.

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t11_product.py run   # about 15 minutes; deletes its agent
```

No browser sign-in is needed: it runs with the invoker's machine token.
