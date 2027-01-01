import { useState, type FormEvent } from "react";
import { Link } from "react-router";
import { api } from "../api";
import type { Agent, Deployment, EvalCase } from "../api/types";
import { Badge, ErrorNote, useData, when } from "../components/ui";

const LABEL: Record<Deployment["state"], [string, "plain" | "ok" | "no" | "wait"]> = {
  building: ["Building", "wait"], evaluating: ["Running tests", "wait"], evaluation_failed: ["Held: a test failed", "no"],
  awaiting_approval: ["Waiting for approval", "wait"], promoting: ["Going live", "wait"], live: ["Live", "ok"],
  previous: ["Previous", "plain"], retired: ["Retired", "plain"], build_failed: ["Build failed", "no"], rejected: ["Rejected", "no"],
};
const STEPS = ["building", "evaluating", "live"] as const;
const WORKING = ["building", "evaluating", "promoting"];

function TestCases({ agentId }: { agentId: string }) {
  const { data: cases = [], reload } = useData(() => api.testCases(agentId), [agentId]);
  const save = async (next: EvalCase[]) => {
    await api.saveTestCases(agentId, next);
    reload();
  };
  const add = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const tool = String(form.get("tool")).trim();
    void save([...cases, {
      name: String(form.get("name")), message: String(form.get("message")),
      ...(tool && (form.get("rule") === "not" ? { tools_not_called: [tool] } : { tools_called: [tool] })),
    }]);
    event.currentTarget.reset();
  };
  return (
    <section className="card stack">
      <h2>Test cases</h2>
      <p className="muted small">Every new version must pass these before it goes live.</p>
      {cases.map((test, i) => (
        <div key={i} className="row between rule">
          <div>
            <strong>{test.name}</strong>
            <p className="muted small">
              “{test.message}”
              {test.tools_called?.length ? ` must call ${test.tools_called.join(", ")}` : ""}
              {test.tools_not_called?.length ? ` must not call ${test.tools_not_called.join(", ")}` : ""}
            </p>
          </div>
          <button className="btn small" onClick={() => void save(cases.filter((_, k) => k !== i))}>Remove</button>
        </div>
      ))}
      <details>
        <summary>Add a test case</summary>
        <form className="stack" onSubmit={add}>
          <label>Name<input name="name" required maxLength={80} /></label>
          <label>Message to send<input name="message" required maxLength={2000} /></label>
          <div className="row">
            <select name="rule" aria-label="Rule"><option value="call">must call</option><option value="not">must not call</option></select>
            <input name="tool" placeholder="tool name, such as getOrder" aria-label="Tool name" />
          </div>
          <button className="btn">Add</button>
        </form>
      </details>
    </section>
  );
}

export function Publish({ agent }: { agent: Agent }) {
  const [reason, setReason] = useState("");
  const [problem, setProblem] = useState<string>();
  const { data, reload } = useData(async () => {
    const versions = await api.versions(agent.id);
    const newest = versions.items[0];
    return { ...versions, report: newest ? await api.report(agent.id, newest.deployment.id) : undefined };
  }, [agent.id], 800);

  if (!data) return null;
  const { pointers, items, report } = data;
  const newest = items[0]?.deployment;
  const working = !!newest && WORKING.includes(newest.state);
  const version = (deploymentId: string | null) => items.find((v) => v.deployment.id === deploymentId)?.deployment.version;

  const act = (action: () => Promise<void>) => async () => {
    try {
      await action();
      setProblem(undefined);
      reload();
    } catch (error) {
      setProblem((error as Error).message);
    }
  };

  return (
    <div className="split">
      <div className="stack">
        <section className="card stack">
          <div className="row between">
            <div>
              <h2>{pointers.live ? `Version ${version(pointers.live)} is live` : "Nothing is live yet"}</h2>
              {pointers.previous && <p className="muted">Version {version(pointers.previous)} stays ready.</p>}
            </div>
            <div className="row">
              {pointers.previous && <button className="btn" onClick={act(() => api.rollback(agent.id))}>{(version(pointers.previous) ?? 0) < (version(pointers.live) ?? 0) ? "Roll back to" : "Switch back to"} v{version(pointers.previous)}</button>}
              <button className="btn primary" disabled={working} onClick={act(() => api.publish(agent.id))}>Publish draft</button>
            </div>
          </div>
          <ErrorNote message={problem} />

          {newest && (
            <>
              <p><strong>Version {newest.version}</strong> <Badge tone={LABEL[newest.state][1]}>{LABEL[newest.state][0]}</Badge></p>
              <ol className="steps">
                {STEPS.map((step, i) => {
                  const at = newest.state === "evaluation_failed" || newest.state === "rejected" ? 1 : Math.max(STEPS.indexOf(newest.state as never), 0);
                  const done = newest.state === "live" || newest.state === "previous" || newest.state === "retired" || i < at;
                  return <li key={step} className={done ? "done" : i === at ? "now" : ""}>{["Build", "Test", "Live"][i]}</li>;
                })}
              </ol>
              {working && <p className="muted small">The real service takes about 4 minutes. This preview is faster.</p>}
              {newest.state === "live" && <p><Link className="btn" to={`/agents/${agent.id}/chat`}>Chat with version {newest.version}</Link></p>}
            </>
          )}

          {report?.evaluation?.override_reason && (
            <p className="muted small">A test failed. An owner let this version go live: “{report.evaluation.override_reason}”</p>
          )}

          {report?.evaluation && (
            <ul className="results">
              {report.evaluation.cases.map((c) => (
                <li key={c.name}>
                  <Badge tone={c.passed ? "ok" : "no"}>{c.passed ? "Passed" : "Failed"}</Badge> <strong>{c.name}</strong>
                  {c.failures.map((f) => <p key={f} className="muted small">{f}</p>)}
                </li>
              ))}
            </ul>
          )}

          {newest?.state === "evaluation_failed" && (
            <div className="stack held">
              <p>Version {newest.version} is not live. Fix the draft and publish again, or override with a reason.</p>
              <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Why is it safe to go live?" aria-label="Reason for override" maxLength={500} />
              <div className="row">
                <button className="btn" disabled={!reason.trim()} onClick={act(() => api.override(agent.id, newest.id, reason))}>Override and go live</button>
                <button className="btn" onClick={act(() => api.reject(agent.id, newest.id))}>Reject</button>
              </div>
            </div>
          )}
        </section>

        {items.length > 0 && (
          <section className="card scroll-x">
            <h2>Versions</h2>
            <table>
              <thead><tr><th>Version</th><th>Status</th><th>Tools</th><th>Published</th></tr></thead>
              <tbody>
                {items.map(({ deployment, operations }) => (
                  <tr key={deployment.id}>
                    <td>v{deployment.version}</td>
                    <td><Badge tone={LABEL[deployment.state][1]}>{LABEL[deployment.state][0]}</Badge></td>
                    <td><code>{operations.join(", ") || "none"}</code></td>
                    <td className="muted">{when(deployment.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        )}
      </div>
      <TestCases agentId={agent.id} />
    </div>
  );
}
