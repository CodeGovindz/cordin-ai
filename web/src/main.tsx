import { StrictMode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Link, Navigate, NavLink, Route, Routes, useLocation, useNavigate, useParams } from "react-router";
import { api, preview } from "./api";
import { Empty, ErrorNote, money, useData } from "./components/ui";
import { Agents } from "./pages/Agents";
import { Build } from "./pages/Build";
import { Login, Waitlist } from "./pages/Entry";
import { Chat, History } from "./pages/Live";
import { Publish } from "./pages/Publish";
import "./styles.css";

const TABS = [["build", "Build"], ["publish", "Publish"], ["chat", "Chat"], ["history", "History"]] as const;

function AgentPage() {
  const { id = "", tab = "build" } = useParams();
  const { data: agent, error, reload } = useData(() => api.agent(id), [id, tab]);
  if (!agent || agent.id !== id) return <ErrorNote message={error} />;
  return (
    <>
      <p className="small"><Link to="/agents">Agents</Link> / {agent.name}</p>
      <h1>{agent.name}</h1>
      <nav className="tabs" aria-label="Agent">
        {TABS.map(([path, label]) => <NavLink key={path} to={`/agents/${id}/${path}`}>{label}</NavLink>)}
      </nav>
      {tab === "build" && <Build key={agent.revision} agent={agent} onSaved={reload} />}
      {tab === "publish" && <Publish agent={agent} />}
      {tab === "chat" && <Chat agent={agent} />}
      {tab === "history" && <History agent={agent} />}
    </>
  );
}

function Signed({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const { data: me, error } = useData(async () => ({ user: await api.me() }), []);
  const { data: usage, reload } = useData(async () => (preview ? api.usage() : null), [location.pathname], preview ? 2000 : undefined);
  useEffect(reload, [location.pathname]);
  if (!me) return <ErrorNote message={error} />;
  if (!me.user) return <Navigate to="/login" replace />;
  const signOut = async () => {
    await api.signOut();
    navigate("/login");
  };
  return (
    <>
      <header className="top">
        <Link to="/agents" className="brand"><img src="/img/mascot-idle.webp" alt="" />Cordin AI</Link>
        {preview && <NavLink to="/agents">Agents</NavLink>}
        <span className="grow" />
        {usage && <span className="budget" title="Estimated model spend this month">{money(usage.workspace.spent_micro_usd)} of {money(usage.workspace.budget_micro_usd)} this month</span>}
        <span className="muted email">{me.user.user.email}</span>
        <button className="btn small" onClick={() => void signOut()}>Sign out</button>
      </header>
      <main className="page">
        {preview ? children : (
          <Empty title="You’re in" pose="yes">
            <p className="muted">Building agents in the browser is coming soon.</p>
            <a className="btn" href="https://github.com/CodeGovindz/cordin-ai#using-the-api">Use the API meanwhile</a>
          </Empty>
        )}
      </main>
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <Routes>
        <Route path="/waitlist" element={<Waitlist />} />
        <Route path="/login" element={<Login />} />
        <Route path="/agents" element={<Signed><Agents /></Signed>} />
        <Route path="/agents/:id/:tab" element={<Signed><AgentPage /></Signed>} />
        <Route path="*" element={<Navigate to="/agents" replace />} />
      </Routes>
    </BrowserRouter>
  </StrictMode>,
);
