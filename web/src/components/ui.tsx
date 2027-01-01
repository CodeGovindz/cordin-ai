import { useCallback, useEffect, useState, type ReactNode } from "react";

/** Load something, keep it, and reload on demand or on a timer while `every` is set. */
export function useData<T>(load: () => Promise<T>, deps: unknown[], every?: number) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<string>();
  const reload = useCallback(() => {
    load().then(
      (value) => {
        setData(value);
        setError(undefined);
      },
      (problem: Error) => setError(problem.message),
    );
  }, deps);
  useEffect(reload, [reload]);
  useEffect(() => {
    if (!every) return;
    const timer = setInterval(reload, every);
    return () => clearInterval(timer);
  }, [reload, every]);
  return { data, error, reload };
}

export const money = (micro: number) => `$${(micro / 1_000_000).toFixed(micro && micro < 10_000 ? 4 : 2)}`;
export const when = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

export function Badge({ tone = "plain", children }: { tone?: "plain" | "ok" | "no" | "wait"; children: ReactNode }) {
  return <span className={`badge ${tone}`}>{children}</span>;
}

export function Empty({ title, pose = "idle", children }: { title: string; pose?: "idle" | "yes" | "stop"; children?: ReactNode }) {
  return (
    <div className="empty">
      <img src={`/img/mascot-${pose}.webp`} alt="" width={140} />
      <h2>{title}</h2>
      {children}
    </div>
  );
}

export function ErrorNote({ message }: { message?: string }) {
  return message ? <p className="error" role="alert">{message}</p> : null;
}
