/* The hosted API, on the same origin. So far: sign-in and the waitlist. */
import type { Api, Me } from "./types";

class Refused extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init: { method?: string; body?: unknown; csrf?: string } = {}): Promise<T> {
  const headers: Record<string, string> = {};
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (init.csrf) headers["X-CSRF-Token"] = init.csrf;
  const response = await fetch(path, {
    method: init.method ?? "GET",
    headers,
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  const reply = await response.json().catch(() => null);
  if (!response.ok || reply === null) {
    const error = (reply as { error?: { code?: string; message?: string } } | null)?.error;
    throw new Refused(response.status, error?.code ?? "unknown", error?.message ?? "Something went wrong. Please try again.");
  }
  return reply as T;
}

async function me(): Promise<Me | null> {
  try {
    return await call<Me>("/v1/me");
  } catch (problem) {
    if (problem instanceof Refused && problem.status === 401) return null;
    throw problem;
  }
}

const later = () => Promise.reject(new Error("This is not available in the app yet."));

export const liveApi: Api = {
  me,
  async signIn(provider) {
    const query = new URLSearchParams({ return_to: "/agents", ...(provider === "google" && { provider }) });
    window.location.assign(`/auth/login?${query}`);
    // The page is leaving: never resolve, so nothing runs after this.
    await new Promise(() => undefined);
  },
  async signOut() {
    const session = await me();
    if (!session) return;
    const { logout_url } = await call<{ logout_url: string }>("/auth/logout", { method: "POST", csrf: session.session.csrf_token });
    window.location.assign(logout_url);
    await new Promise(() => undefined);
  },
  async joinWaitlist(entry) {
    await call("/v1/waitlist", { method: "POST", body: entry });
  },
  usage: later,
  agents: later,
  agent: later,
  createAgent: later,
  createSample: later,
  saveAgent: later,
  connectors: later,
  testCases: later,
  saveTestCases: later,
  publish: later,
  versions: later,
  report: later,
  override: later,
  reject: later,
  rollback: later,
  testChat: later,
  invoke: later,
  runs: later,
  transcript: later,
};
