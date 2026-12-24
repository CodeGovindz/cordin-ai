# ADR-0011: Built-in tools and the tool-call hook

- **Status:** Accepted. Extends ADR-0005 (pins and drift), ADR-0006 (metering) and
  ADR-0009 (the builder).
- **Date:** 2026-12-24
- **Evidence level:** Validated (offline tests; live spike and product test, `docs/research/task-11/findings-11.md`, F70–F75)
- **Related tasks:** Task 11, 11b, 14

## Context

AgentCore Harness offers built-in tools: `shell`, `read`/`write`/`edit`, `todo_write`,
`retrieve_context`, `subagent` and `web_fetch`, plus Code Interpreter and Browser. Some
are dangerous for Cordin:

- `shell` and the file tools run in the runtime VM, where the agent role's credentials
  can be fetched (R2a F3);
- `web_fetch` can reach the runtime's own loopback services (F73).

ADR-0005 needs every tool chosen exactly and pinned per version. A `before_tool_call`
lifecycle hook can allow or deny each call. Its payload names neither the agent nor the
version (F71), but hooks are saved in each harness version (F70).

## Decision

1. **Offered built-ins:** `todo_write`, `retrieve_context` and the AWS-managed Code
   Interpreter (`aws.codeinterpreter.v1`: no internet, no IAM role, F74). An agent lists
   them in `builtin_tools`. Like connector tools, they run only in published versions.
   **Not offered:**
   - `shell`, `read`, `write` and `edit`: they expose the agent role's credentials;
   - `subagent`: it multiplies cost;
   - Browser: open internet, prompt injection, cost;
   - `web_fetch`: comes in Task 11b, with host rules (F73).
2. **Exact selectors:** `todo_write`, `retrieve_context` and `@code_interpreter`, next to
   the gateway selectors. Never `*` or `@builtin`.
3. **One hook per version with built-ins:** `before_tool_call` on the shared
   `cordin-<stage>-tool-hook` Lambda, with `failureMode: deny` and a 10 s timeout.
   - **The hook is named after its rules:** `cordin_` plus 32 hex of the SHA-256 of the
     rules' canonical JSON.
   - **Rules are content-addressed:** they are written to `cordin-<stage>-tool-rules`
     (on demand, retained if the stack is deleted) before the harness version that names
     them, once, and never changed. Equal rules share an item.
   - **What the hook decides:** it allows gateway tools (Cedar checks those) and the
     built-ins its rules list. It denies anything else, unknown rules, and rules whose
     content does not hash to their name.
   - **`hooks` is always sent,** `[]` without built-ins, so a new version never keeps an
     older version's hook.
4. **Role grants follow use:** an agent role may invoke the hook and use the managed Code
   Interpreter only while a new or retained version needs them. The agent boundary caps
   both at that one function and that one AWS-owned interpreter.
5. **Drift:** a version's hook name must match its manifest's `tool_rules_name`, and the
   rules item must exist with its content unchanged.
6. **Code Interpreter is metered by estimate:**
   - each call is charged 13,064 micro-USD: 2 vCPU for 60 s plus 4 GB until the 900 s
     session timeout, at the Price List rates of 2026-12-24;
   - runs reserve one call per model step;
   - a call the hook denies is still charged.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| `allowedTools` only, no hook | No place to check a URL for `web_fetch` (11b), and no second check behind the selectors, as Cedar is for gateway tools |
| Rules keyed by agent and version | The payload carries neither (F71) |
| Read the harness version's config from the hook | The payload has no version, and a lookup per call adds a control-plane call to every tool call |
| A hook on every published version | Without built-ins, `allowedTools` lists only gateway tools, already checked by Cedar; the hook would add a Lambda call each time |
| Offer `shell` and files behind the hook | The hook sees the command, not what it does; a root shell reaches the role's credentials (R2a F3) |
| Not metering Code Interpreter | Workspace budgets would understate spend |
| Charging measured Code Interpreter time | Nothing reports it to Cordin (no stream field, no management event, F74) |

## Evidence

- Live: `docs/research/task-11/findings-11.md` F70–F75.
- [Harness tools](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html),
  [lifecycle hooks](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-lifecycle-hooks.html),
  [harness security](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-security.html),
  [AgentCore pricing](https://aws.amazon.com/bedrock/agentcore/pricing/).

## Consequences

- Agents can keep task lists, page large tool results and run sandboxed Python, with
  each version's tool set pinned and restored on rollback.
- Every built-in tool call costs one Lambda invocation (2 ms warm; a cold start adds
  about 0.5 s, F75).
- Code Interpreter estimates are high on purpose; compare them with Cost Explorer before
  lowering them.
- The rules table only grows, by a few hundred bytes per distinct rule set.
- A Lambda outage denies built-in tool calls (fail closed); gateway tools still need the
  hook to answer, because a version with built-ins sends every tool call through it.

## Open uncertainties

- Whether the harness stops Code Interpreter sessions when a run ends (the estimate
  assumes it does not).
- `web_fetch` redirect handling to internal addresses (403, source unknown): Task 11b.

## Acceptance test

- `backend/tests/unit/test_builtins.py` (spec rules and hashes, names shared with the
  hook, compiled requests, role grants, cost estimate)
- `backend/tests/unit/test_builtins_builder.py` (rules before the harness, grants for
  retained versions, drift of hooks and rules)
- `backend/tests/db/test_builtin_metering.py` (charged per call; reservation per step)
- `infra/tests/test_tool_hook.py`, `test_tool_hook_stack.py`,
  `test_agents_stack.py::test_built_in_tools_reach_only_the_hook_and_aws_code_interpreter`
- Live: `backend/spikes/t11_builtins.py`, `backend/spikes/t11_product.py`
