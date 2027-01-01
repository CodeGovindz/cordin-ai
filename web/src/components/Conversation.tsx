import { useEffect, useRef, useState, type FormEvent } from "react";
import type { RunEvent } from "../api/types";

type Line =
  | { kind: "me" | "bot" | "problem"; text: string }
  | { kind: "tool"; id: string; name: string; input: string; status: "running" | "success" | "error"; result: string };

/** A chat that shows each tool call as it happens. */
export function Conversation({
  send, suggestions, placeholder, onFinished,
}: {
  send: (message: string, on: (e: RunEvent) => void) => Promise<void>;
  suggestions: string[];
  placeholder: string;
  onFinished?: () => void;
}) {
  const [lines, setLines] = useState<Line[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const log = useRef<HTMLDivElement>(null);
  useEffect(() => {
    log.current?.scrollTo({ top: log.current.scrollHeight });
  }, [lines]);

  const apply = (event: RunEvent) => {
    setLines((all) => {
      if (event.type === "text_delta") {
        const last = all[all.length - 1];
        return last?.kind === "bot"
          ? [...all.slice(0, -1), { ...last, text: last.text + event.text }]
          : [...all, { kind: "bot", text: event.text }];
      }
      if (event.type === "tool_call") {
        return [...all, { kind: "tool", id: event.tool_use_id, name: event.name, input: JSON.stringify(event.input), status: "running", result: "" }];
      }
      if (event.type === "tool_result") {
        return all.map((l) => (l.kind === "tool" && l.id === event.tool_use_id ? { ...l, status: event.status, result: event.preview } : l));
      }
      if (event.type === "error") return [...all, { kind: "problem", text: event.message }];
      return all;
    });
  };

  const submit = async (message: string) => {
    if (!message.trim() || busy) return;
    setBusy(true);
    setText("");
    setLines((all) => [...all, { kind: "me", text: message }]);
    try {
      await send(message, apply);
    } catch (problem) {
      setLines((all) => [...all, { kind: "problem", text: (problem as Error).message }]);
    }
    setBusy(false);
    onFinished?.();
  };

  return (
    <div className="chat">
      <div className="chat-log" ref={log} aria-live="polite">
        {lines.length === 0 && <p className="muted center">Send a message to start.</p>}
        {lines.map((line, i) =>
          line.kind === "tool" ? (
            <details key={i} className={`call ${line.status}`}>
              <summary>
                <span className="dot" /> <code>{line.name}</code>
                <em>{line.status === "running" ? "calling" : line.status === "success" ? "allowed" : "failed"}</em>
              </summary>
              <pre>{`input  ${line.input}\nresult ${line.result || "…"}`}</pre>
            </details>
          ) : (
            <p key={i} className={`msg ${line.kind}`}>{line.text}</p>
          ),
        )}
      </div>
      <div className="chips">
        {suggestions.map((s) => (
          <button key={s} type="button" className="chip" disabled={busy} onClick={() => void submit(s)}>{s}</button>
        ))}
      </div>
      <form
        className="chat-form"
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          void submit(text);
        }}
      >
        <input value={text} onChange={(e) => setText(e.target.value)} placeholder={placeholder} aria-label="Message" maxLength={10000} />
        <button className="btn primary" disabled={busy || !text.trim()}>Send</button>
      </form>
    </div>
  );
}
