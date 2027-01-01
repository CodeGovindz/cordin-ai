import { useState } from "react";
import { Link } from "react-router";
import { api } from "../api";
import type { Agent } from "../api/types";
import { Conversation } from "../components/Conversation";
import { Badge, Empty, money, useData, when } from "../components/ui";

export function Chat({ agent }: { agent: Agent }) {
  const { data } = useData(async () => {
    const [{ pointers, items }, connectors] = await Promise.all([api.versions(agent.id), api.connectors()]);
    return { live: items.find((v) => v.deployment.id === pointers.live), connectors };
  }, [agent.id]);

  if (!data) return null;
  if (!data.live) {
    return (
      <Empty title="Publish the agent first">
        <Link className="btn primary" to={`/agents/${agent.id}/publish`}>Go to publishing</Link>
      </Empty>
    );
  }
  const allowed = data.live.operations;
  return (
    <div className="split chat-split">
      <section className="card">
        <h2>Chat with version {data.live.deployment.version}</h2>
        <Conversation
          send={(message, on) => api.invoke(agent.id, message, on)}
          suggestions={["Where is order 4417?", "Refund it."]}
          placeholder="Ask about an order"
        />
      </section>
      <aside className="card">
        <h2>What it can touch</h2>
        <ul className="touch">
          {data.connectors.flatMap((c) => c.operations).map((o) => (
            <li key={o.operation_id}>
              <code>{o.operation_id}</code>
              {allowed.includes(o.operation_id) ? <Badge tone="ok">Allowed</Badge> : <Badge tone="no">Not published</Badge>}
            </li>
          ))}
        </ul>
        <p className="muted small">Version {data.live.deployment.version} is not offered the operations it was not published with.</p>
      </aside>
    </div>
  );
}

export function History({ agent }: { agent: Agent }) {
  const [open, setOpen] = useState<string>();
  const { data: runs } = useData(() => api.runs(agent.id), [agent.id]);
  const { data: transcript } = useData(async () => (open ? api.transcript(open) : null), [open]);

  if (!runs) return null;
  if (runs.length === 0) return <Empty title="No runs yet"><p className="muted">Chat with the agent and each run appears here.</p></Empty>;
  return (
    <div className="split">
      <section className="card scroll-x">
        <h2>Runs</h2>
        <table>
          <thead><tr><th>When</th><th>Type</th><th>Status</th><th>Cost</th></tr></thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.id} className={open === run.id ? "open" : ""}>
                <td><button className="linkish" onClick={() => setOpen(run.id)}>{when(run.started_at)}</button></td>
                <td>{run.kind === "test_chat" ? "Draft test" : `Version ${run.version}`}</td>
                <td><Badge tone={run.status === "succeeded" ? "ok" : "no"}>{run.status}</Badge></td>
                <td>{money(run.cost_micro_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="card stack">
        <h2>What happened</h2>
        {!open && <p className="muted">Choose a run.</p>}
        {open && transcript === null && <p className="muted">No text is kept for draft tests, or when run history is off.</p>}
        {transcript && transcript.run_id === open && (
          <>
            <p className="msg me">{transcript.message}</p>
            {transcript.tools.map((tool, i) => (
              <div key={i} className={`call ${tool.status}`}>
                <span className="dot" /> <code>{tool.name}</code> <em>{tool.status === "success" ? "allowed" : tool.status}</em>
                <pre>{`input  ${tool.input}\nresult ${tool.result}`}</pre>
              </div>
            ))}
            <p className="msg bot">{transcript.answer}</p>
            <p className="muted small">Kept until {when(transcript.kept_until)}.</p>
          </>
        )}
      </section>
    </div>
  );
}
