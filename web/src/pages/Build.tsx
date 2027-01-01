import { useState, type FormEvent } from "react";
import { api } from "../api";
import type { Agent, AgentSpec, Connector } from "../api/types";
import { Conversation } from "../components/Conversation";
import { ErrorNote, useData } from "../components/ui";

export function Build({ agent, onSaved }: { agent: Agent; onSaved: () => void }) {
  const [spec, setSpec] = useState<AgentSpec>(agent);
  const [problem, setProblem] = useState<string>();
  const [saved, setSaved] = useState(false);
  const { data: connectors = [] } = useData(() => api.connectors(), []);

  const change = (part: Partial<AgentSpec>) => {
    setSpec({ ...spec, ...part });
    setSaved(false);
  };
  const toggle = (connector: Connector, name: string, on: boolean) => {
    const current = spec.tools.find((t) => t.connector_id === connector.id)?.operations ?? [];
    const operations = on ? [...current, name] : current.filter((o) => o !== name);
    const others = spec.tools.filter((t) => t.connector_id !== connector.id);
    change({ tools: operations.length ? [...others, { connector_id: connector.id, operations }] : others });
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    try {
      await api.saveAgent(agent.id, spec, agent.revision);
      setProblem(undefined);
      setSaved(true);
      onSaved();
    } catch (error) {
      setProblem((error as Error).message);
    }
  };

  return (
    <div className="split">
      <form className="card stack" onSubmit={submit}>
        <label>Name<input value={spec.name} required maxLength={100} onChange={(e) => change({ name: e.target.value })} /></label>
        <label>Description<input value={spec.description} maxLength={500} onChange={(e) => change({ description: e.target.value })} /></label>
        <label>Instructions<textarea rows={6} required value={spec.instructions} onChange={(e) => change({ instructions: e.target.value })} /></label>
        <label>Model
          <select value={spec.model.model_id} onChange={(e) => change({ model: { provider: "bedrock", model_id: e.target.value } })}>
            <option value="us.amazon.nova-2-lite-v1:0">Amazon Nova 2 Lite</option>
          </select>
        </label>
        <fieldset>
          <legend>Tools this agent may call</legend>
          {connectors.map((connector) => (
            <div key={connector.id}>
              <p><strong>{connector.name}</strong> <span className="muted small">{connector.description}</span></p>
              {connector.operations.map((o) => (
                <label key={o.operation_id} className="check">
                  <input
                    type="checkbox"
                    checked={spec.tools.some((t) => t.connector_id === connector.id && t.operations.includes(o.operation_id))}
                    onChange={(e) => toggle(connector, o.operation_id, e.target.checked)}
                  />
                  <code>{o.operation_id}</code> <span className="muted">{o.summary}</span>
                </label>
              ))}
            </div>
          ))}
        </fieldset>
        <label className="check"><input type="checkbox" checked={!!spec.record_runs} onChange={(e) => change({ record_runs: e.target.checked })} />Keep run history for 30 days</label>
        <label className="check"><input type="checkbox" checked={!!spec.memory} onChange={(e) => change({ memory: e.target.checked })} />Long-term memory</label>
        <ErrorNote message={problem} />
        <div className="row">
          <button className="btn primary">Save draft</button>
          {saved && <span className="muted" role="status">Saved. Publish to use these changes.</span>}
        </div>
      </form>

      <section className="card">
        <h2>Test the draft</h2>
        <p className="muted small">Tools are off here. Publish the agent to see it use them.</p>
        <Conversation
          send={(message, on) => api.testChat(agent.id, message, on)}
          suggestions={["What can you do?"]}
          placeholder="Ask the draft something"
        />
      </section>
    </div>
  );
}
