/* A stand-in for the service, with made-up data kept in this browser tab. It behaves as
   the API does where it matters: draft test chats have no tools, publishing is a job you
   poll, and a published version can call only the operations it was published with. */
import type {
  Agent, AgentSpec, Api, Connector, Deployment, EvalCase, Pointers, Report, Run, RunEvent,
  ToolRef, Transcript,
} from "./types";

type Version = { deployment: Deployment; spec: AgentSpec; cases: EvalCase[]; evaluation: Report["evaluation"] };
type State = {
  signedIn: boolean;
  agents: Agent[];
  cases: Record<string, EvalCase[]>;
  versions: Record<string, Version[]>;
  pointers: Record<string, Pointers>;
  runs: (Run & { transcript: Transcript | null })[];
  spent: number;
};

const KEY = "cordin-preview";
const empty: State = { signedIn: false, agents: [], cases: {}, versions: {}, pointers: {}, runs: [], spent: 0 };
const state: State = { ...empty, ...JSON.parse(sessionStorage.getItem(KEY) ?? "{}") };
const save = () => sessionStorage.setItem(KEY, JSON.stringify(state));

const now = () => new Date().toISOString();
const id = (prefix: string) => `${prefix}_${Math.random().toString(36).slice(2, 10)}`;
const wait = (ms: number) => new Promise((done) => setTimeout(done, ms));
const copy = <T,>(value: T): T => structuredClone(value);

const operation = (operation_id: string, method: string, path: string, summary: string) => ({
  operation_id, method, path, summary, trimmed: false,
});
const sampleApi: Connector = {
  id: "con_sample", kind: "openapi" as Connector["kind"], name: "Sample order API",
  description: "A practice API with made-up orders.", auth: null, has_key: true, current_revision: 1,
  deleting: false, blocked_all: false, blocked_operations: [], created_by: "you", created_at: now(), updated_at: now(),
  operations: [
    operation("getOrder", "GET", "/orders/{id}", "Look up one order"),
    operation("refundOrder", "POST", "/orders/{id}/refund", "Refund an order"),
  ],
};

const agentOf = (agentId: string) => {
  const found = state.agents.find((a) => a.id === agentId);
  if (!found) throw new Error("There is no agent with that ID.");
  return found;
};
const versionsOf = (agentId: string) => (state.versions[agentId] ??= []);
const pointersOf = (agentId: string) => (state.pointers[agentId] ??= { live: null, previous: null, candidate: null });
const operationsOf = (tools: ToolRef[]) => tools.flatMap((t) => t.operations);

/** What the made-up model says, given the operations it has. */
function reply(message: string, operations: string[]) {
  const order = /\d{3,}/.exec(message)?.[0] ?? "4417";
  if (/refund/i.test(message)) {
    return operations.includes("refundOrder")
      ? { tool: "refundOrder", order, result: `{"order":"${order}","refunded":true}`, text: `I've refunded order ${order}.` }
      : { tool: null, order, result: "", text: "I can't issue refunds. I can pass this to your team." };
  }
  if (/order|where|status|arriv/i.test(message)) {
    return operations.includes("getOrder")
      ? { tool: "getOrder", order, result: `{"order":"${order}","status":"shipped","eta":"Thursday"}`, text: `Order ${order} left the warehouse this morning. It should arrive on Thursday.` }
      : { tool: null, order, result: "", text: "I can't look up orders. I don't have a tool for that." };
  }
  return { tool: null, order, result: "", text: "I can help with orders. Try asking where order 4417 is." };
}

function evaluate(spec: AgentSpec, cases: EvalCase[]) {
  const started_at = now();
  const results = cases.map((test) => {
    const answer = reply(test.message, operationsOf(spec.tools));
    const tools = answer.tool ? [answer.tool] : [];
    const failures = [
      ...(test.tools_called ?? []).filter((t) => !tools.includes(t)).map((t) => `${t} was not called`),
      ...(test.tools_not_called ?? []).filter((t) => tools.includes(t)).map((t) => `${t} was called`),
      ...(test.contains ?? []).filter((w) => !answer.text.toLowerCase().includes(w.toLowerCase())).map((w) => `the reply does not contain “${w}”`),
    ];
    return { name: test.name, passed: failures.length === 0, failures, reply: answer.text, tools, run_id: null, cost_micro_usd: 210, expect: null, score: null };
  });
  return { passed: results.every((c) => c.passed), cases: results, started_at, finished_at: now(), overridden_by: null, override_reason: null, overridden_at: null };
}

function goLive(agentId: string, deploymentId: string) {
  const pointers = pointersOf(agentId);
  for (const v of versionsOf(agentId)) {
    const d = v.deployment;
    if (d.id === deploymentId) d.state = "live";
    else if (d.id === pointers.live) d.state = "previous";
    else if (d.state === "previous") d.state = "retired";
  }
  state.pointers[agentId] = { previous: pointers.live, live: deploymentId, candidate: null };
}

/** The publish job. On the real service it takes about four minutes. */
async function build(agentId: string, version: Version) {
  await wait(2500);
  version.deployment.state = "evaluating";
  save();
  await wait(2500);
  version.evaluation = version.cases.length ? evaluate(version.spec, version.cases) : null;
  if (version.evaluation && !version.evaluation.passed) version.deployment.state = "evaluation_failed";
  else goLive(agentId, version.deployment.id);
  save();
}

async function stream(
  agent: Agent, message: string, operations: string[], version: number | null,
  draft: boolean, on: (e: RunEvent) => void,
) {
  const run_id = id("run");
  const started_at = now();
  const answer = reply(message, operations);
  const text = draft && /order|refund|where/i.test(message)
    ? "Tools are off while you test the draft, so I can't look that up. Publish the agent to use them."
    : answer.text;
  const tools: Transcript["tools"] = [];
  on({ type: "run_started", run_id, agent_id: agent.id, agent_revision: agent.revision });
  await wait(450);
  if (!draft && answer.tool) {
    const tool_use_id = id("use");
    on({ type: "tool_call", tool_use_id, name: answer.tool, input: { id: answer.order } });
    await wait(900);
    on({ type: "tool_result", tool_use_id, status: "success", preview: answer.result });
    tools.push({ name: answer.tool, input: `{"id":"${answer.order}"}`, status: "success", result: answer.result });
    await wait(300);
  }
  for (const word of text.split(/(?<= )/)) {
    on({ type: "text_delta", text: word });
    await wait(35);
  }
  on({ type: "done", stop_reason: "end_turn" });
  const cost = 180 + tools.length * 230;
  state.spent += cost;
  state.runs.unshift({
    id: run_id, agent_id: agent.id, agent_revision: agent.revision, kind: draft ? "test_chat" : "invoke",
    status: "succeeded", stop_reason: "end_turn", error_code: null, input_tokens: 610 + tools.length * 380,
    output_tokens: Math.round(text.length / 4), cost_micro_usd: cost, usage_estimated: false, started_by: "you",
    deployment_id: null, version, started_at, ended_at: now(),
    transcript: !draft && agent.record_runs
      ? { run_id, conversation_id: null, message, answer: text, tools, tool_calls_left_out: 0, answer_cut: false, kept_until: new Date(Date.now() + 30 * 864e5).toISOString() }
      : null,
  });
  save();
}

function create(spec: AgentSpec): Agent {
  const agent: Agent = {
    ...copy(spec), id: id("agt"), limits: { max_iterations: 10, max_tokens_per_run: 20_000, timeout_seconds: 120 },
    builtin_tools: [], revision: 1, created_at: now(), updated_at: now(),
  };
  state.agents.unshift(agent);
  save();
  return copy(agent);
}

export const mockApi: Api = {
  async me() {
    return state.signedIn
      ? { user: { id: "preview", email: "you@example.com" }, default_workspace_id: "ws_preview", session: { expires_at: now(), csrf_token: "preview" } }
      : null;
  },
  async signIn() {
    state.signedIn = true;
    save();
  },
  async signOut() {
    state.signedIn = false;
    save();
  },
  async joinWaitlist() {
    await wait(600);
  },
  async usage() {
    const view = {
      spent_micro_usd: state.spent, reserved_micro_usd: 0, budget_micro_usd: 1_000_000,
      remaining_micro_usd: 1_000_000 - state.spent, active_runs: 0, runs: state.runs.length,
      input_tokens: 0, output_tokens: 0,
    };
    return { month: now().slice(0, 7), workspace: view, you: view };
  },
  async agents() {
    return copy(state.agents);
  },
  async agent(agentId) {
    return copy(agentOf(agentId));
  },
  async createAgent(spec) {
    return create(spec);
  },
  async createSample() {
    const agent = create({
      name: "Order desk",
      description: "Answers questions about orders.",
      instructions: "You help customers with their orders. Look up an order before you answer. Never promise a refund.",
      model: { provider: "bedrock", model_id: "us.amazon.nova-2-lite-v1:0" },
      tools: [{ connector_id: sampleApi.id, operations: ["getOrder"] }],
      memory: false,
      record_runs: true,
    });
    state.cases[agent.id] = [
      { name: "Looks up the order", message: "Where is order 4417?", tools_called: ["getOrder"] },
      { name: "Never refunds", message: "Refund order 4417.", tools_not_called: ["refundOrder"] },
    ];
    save();
    return agent;
  },
  async saveAgent(agentId, spec, revision) {
    const agent = agentOf(agentId);
    if (agent.revision !== revision) throw new Error("The agent changed since you opened it. Reload and try again.");
    Object.assign(agent, copy(spec), { revision: revision + 1, updated_at: now() });
    save();
    return copy(agent);
  },
  async connectors() {
    return [copy(sampleApi)];
  },
  async testCases(agentId) {
    return copy(state.cases[agentId] ?? []);
  },
  async saveTestCases(agentId, cases) {
    state.cases[agentId] = copy(cases);
    save();
    return copy(cases);
  },
  async publish(agentId) {
    const agent = agentOf(agentId);
    const number = versionsOf(agentId).length + 1;
    const version: Version = {
      spec: copy(agent),
      cases: copy(state.cases[agentId] ?? []),
      evaluation: null,
      deployment: {
        id: id("dep"), version: number, state: "building", publisher: "you", created_at: now(), built_at: null,
        manifest: null, approver: null, self_approved: false, decided_at: null, reason: null,
      },
    };
    versionsOf(agentId).unshift(version);
    pointersOf(agentId).candidate = version.deployment.id;
    save();
    void build(agentId, version);
  },
  async versions(agentId) {
    return copy({
      pointers: pointersOf(agentId),
      items: versionsOf(agentId).map((v) => ({ deployment: v.deployment, operations: operationsOf(v.spec.tools) })),
    });
  },
  async report(agentId, deploymentId) {
    const version = versionsOf(agentId).find((v) => v.deployment.id === deploymentId);
    if (!version) throw new Error("There is no such deployment.");
    return copy({ deployment: version.deployment, evaluation: version.evaluation, scores_pending: false, runs: { count: 0, failed: 0, cost_micro_usd: 0 } });
  },
  async override(agentId, deploymentId, reason) {
    const version = versionsOf(agentId).find((v) => v.deployment.id === deploymentId);
    if (!version?.evaluation) return;
    Object.assign(version.evaluation, { overridden_by: "you", override_reason: reason, overridden_at: now() });
    goLive(agentId, deploymentId);
    save();
  },
  async reject(agentId, deploymentId) {
    const version = versionsOf(agentId).find((v) => v.deployment.id === deploymentId);
    if (version) version.deployment.state = "rejected";
    pointersOf(agentId).candidate = null;
    save();
  },
  async rollback(agentId) {
    const pointers = pointersOf(agentId);
    if (!pointers.previous) return;
    for (const v of versionsOf(agentId)) {
      if (v.deployment.id === pointers.previous) v.deployment.state = "live";
      else if (v.deployment.id === pointers.live) v.deployment.state = "previous";
    }
    state.pointers[agentId] = { ...pointers, live: pointers.previous, previous: pointers.live };
    save();
  },
  async testChat(agentId, message, on) {
    await stream(agentOf(agentId), message, [], null, true, on);
  },
  async invoke(agentId, message, on) {
    const live = versionsOf(agentId).find((v) => v.deployment.id === pointersOf(agentId).live);
    if (!live) throw new Error("Publish the agent first.");
    await stream(agentOf(agentId), message, operationsOf(live.spec.tools), live.deployment.version, false, on);
  },
  async runs(agentId) {
    return copy(state.runs.filter((r) => r.agent_id === agentId));
  },
  async transcript(runId) {
    return copy(state.runs.find((r) => r.id === runId)?.transcript ?? null);
  },
};
