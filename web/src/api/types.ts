/* Shapes come from the API's OpenAPI schema (schema.d.ts), so the screens and the real
   service agree. Run events are streamed and are not in the schema; they mirror
   backend/src/cordin/runners/events.py. */
import type { components } from "./schema";

type S = components["schemas"];

export type ToolRef = { connector_id?: string | null; catalog?: string | null; operations: string[] };
export type Agent = Omit<S["AgentResponse"], "tools"> & { tools: ToolRef[] };
export type AgentSpec = Pick<
  Agent,
  "name" | "description" | "instructions" | "model" | "tools" | "memory" | "record_runs"
>;
export type Deployment = S["DeploymentResponse"];
export type Pointers = Pick<S["DeploymentList"], "live" | "previous" | "candidate">;
export type Report = S["ReportResponse"];
export type EvalCase = S["EvalCase"];
export type Run = S["RunResponse"];
export type Transcript = S["RunTranscript"];
export type Usage = S["UsageResponse"];
export type Me = S["MeResponse"];
export type Connector = S["ConnectorView"] & { operations: S["OperationView"][] };

export type RunEvent =
  | { type: "run_started"; run_id: string; agent_id: string; agent_revision: number }
  | { type: "text_delta"; text: string }
  | { type: "tool_call"; tool_use_id: string; name: string; input: Record<string, unknown> }
  | { type: "tool_result"; tool_use_id: string; status: "success" | "error"; preview: string }
  | { type: "done"; stop_reason: string }
  | { type: "error"; code: string; message: string };

export type VersionSummary = {
  deployment: Deployment;
  /** Operation names this version was published with. */
  operations: string[];
};

/** Everything the screens need. The mock implements it now; a fetch client replaces it. */
export interface Api {
  me(): Promise<Me | null>;
  signIn(provider: "google" | "email"): Promise<void>;
  signOut(): Promise<void>;
  joinWaitlist(entry: { email: string; name: string; use: string }): Promise<void>;
  usage(): Promise<Usage>;
  agents(): Promise<Agent[]>;
  agent(id: string): Promise<Agent>;
  createAgent(spec: AgentSpec): Promise<Agent>;
  createSample(): Promise<Agent>;
  saveAgent(id: string, spec: AgentSpec, revision: number): Promise<Agent>;
  connectors(): Promise<Connector[]>;
  testCases(id: string): Promise<EvalCase[]>;
  saveTestCases(id: string, cases: EvalCase[]): Promise<EvalCase[]>;
  publish(id: string): Promise<void>;
  versions(id: string): Promise<{ pointers: Pointers; items: VersionSummary[] }>;
  report(id: string, deploymentId: string): Promise<Report>;
  override(id: string, deploymentId: string, reason: string): Promise<void>;
  reject(id: string, deploymentId: string): Promise<void>;
  rollback(id: string): Promise<void>;
  testChat(id: string, message: string, on: (e: RunEvent) => void): Promise<void>;
  invoke(id: string, message: string, on: (e: RunEvent) => void): Promise<void>;
  runs(id: string): Promise<Run[]>;
  transcript(runId: string): Promise<Transcript | null>;
}
