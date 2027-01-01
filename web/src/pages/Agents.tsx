import { Link, useNavigate } from "react-router";
import { api } from "../api";
import { Badge, Empty, ErrorNote, useData, when } from "../components/ui";

export function Agents() {
  const navigate = useNavigate();
  const { data, error } = useData(async () => {
    const agents = await api.agents();
    return Promise.all(
      agents.map(async (agent) => {
        const { pointers, items } = await api.versions(agent.id);
        return { agent, live: items.find((v) => v.deployment.id === pointers.live)?.deployment.version };
      }),
    );
  }, []);

  const sample = async () => navigate(`/agents/${(await api.createSample()).id}/build`);
  const blank = async () => {
    const agent = await api.createAgent({
      name: "New agent", description: "", instructions: "Describe what this agent should do.",
      model: { provider: "bedrock", model_id: "us.amazon.nova-2-lite-v1:0" }, tools: [], memory: false, record_runs: true,
    });
    navigate(`/agents/${agent.id}/build`);
  };

  if (!data) return <ErrorNote message={error} />;
  if (data.length === 0) {
    return (
      <Empty title="Start with the sample agent">
        <p className="muted">It answers questions about made-up orders, so you need no API of your own.</p>
        <div className="row center">
          <button className="btn primary" onClick={() => void sample()}>Try the sample agent</button>
          <button className="btn" onClick={() => void blank()}>Create a blank agent</button>
        </div>
      </Empty>
    );
  }
  return (
    <>
      <div className="row between">
        <h1>Agents</h1>
        <button className="btn primary" onClick={() => void blank()}>New agent</button>
      </div>
      <ul className="cards">
        {data.map(({ agent, live }) => (
          <li key={agent.id}>
            <Link className="card link" to={`/agents/${agent.id}/build`}>
              <div className="row between">
                <h3>{agent.name}</h3>
                {live ? <Badge tone="ok">Live v{live}</Badge> : <Badge>Draft</Badge>}
              </div>
              <p className="muted">{agent.description || "No description"}</p>
              <p className="small muted">Changed {when(agent.updated_at)}</p>
            </Link>
          </li>
        ))}
      </ul>
    </>
  );
}
