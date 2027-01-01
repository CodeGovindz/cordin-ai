import { useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { api } from "../api";
import { ErrorNote } from "../components/ui";

function Frame({ pose, children }: { pose: "idle" | "yes"; children: React.ReactNode }) {
  return (
    <main className="entry">
      <img className="cloud a" src="/img/cloud1.webp" alt="" />
      <img className="cloud b" src="/img/cloud2.webp" alt="" />
      <section className="card entry-card">
        <img className="entry-mascot" src={`/img/mascot-${pose}.webp`} alt="" />
        {children}
      </section>
    </main>
  );
}

export function Waitlist() {
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string>();

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    try {
      await api.joinWaitlist({ email: String(form.get("email")), name: String(form.get("name")), use: String(form.get("use")) });
      setSent(true);
    } catch (error) {
      setProblem((error as Error).message);
      setBusy(false);
    }
  };

  if (sent) {
    return (
      <Frame pose="yes">
        <h1>You’re on the list</h1>
        <p className="muted">We’ll email you when your invite is ready.</p>
        <a className="btn" href="https://cordin.tech">Back to the website</a>
      </Frame>
    );
  }
  return (
    <Frame pose="idle">
      <h1>Join the waitlist</h1>
      <p className="muted">Cordin AI is open by invitation.</p>
      <form className="stack" onSubmit={submit}>
        <label>Email<input type="email" name="email" required maxLength={254} autoComplete="email" /></label>
        <label><span>Name <span className="muted">(optional)</span></span><input name="name" maxLength={80} autoComplete="name" /></label>
        <label><span><strong>What would you build with it?</strong> <span className="muted">(optional)</span></span><textarea name="use" rows={3} maxLength={500} /></label>
        <ErrorNote message={problem} />
        <button className="btn primary" disabled={busy}>Join the waitlist</button>
        <p className="small muted">We use your email only to send your invite.</p>
      </form>
      <p>Already invited? <Link to="/login">Sign in</Link></p>
    </Frame>
  );
}

// The API sends a failed sign-in back with one of these two words.
const FAILED: Record<string, string> = {
  not_invited: "That email address is not invited yet. Join the waitlist below.",
  failed: "Sign-in was cancelled or did not work. Please try again.",
};

export function Login() {
  const navigate = useNavigate();
  const [query] = useSearchParams();
  const enter = async (provider: "google" | "email") => {
    await api.signIn(provider);
    navigate("/agents");
  };
  return (
    <Frame pose="idle">
      <h1>Sign in to Cordin</h1>
      <p className="muted">Use the email address that was invited.</p>
      <ErrorNote message={FAILED[query.get("error") ?? ""]} />
      <div className="stack">
        <button className="btn primary" onClick={() => void enter("google")}>Continue with Google</button>
        <button className="btn" onClick={() => void enter("email")}>Sign in with email</button>
      </div>
      <p>No invite yet? <Link to="/waitlist">Join the waitlist</Link></p>
    </Frame>
  );
}
