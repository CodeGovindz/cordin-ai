"""R2a spike: Backend-for-Frontend login with Cognito (authorization code + PKCE,
confidential client). The browser only ever holds an opaque session cookie; Cognito
tokens live in this process's memory.

    $env:AWS_PROFILE = "cordin-dev"
    uv run uvicorn --app-dir spikes r2_bff_login:app --port 8000

Then open http://localhost:8000/login. This is a spike: sessions are in memory and the
cookie is not `Secure` because localhost is plain HTTP. Task 5 builds the real version.
"""

import base64
import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from html import escape
from typing import Any
from urllib.parse import urlencode

import httpx2
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from _common import REGION
from r2_identity import (
    BFF_CLIENT,
    LOCAL_CALLBACK,
    POOL,
    bearer_client,
    find_client,
    find_harness,
    find_pool,
    idp,
    invoke,
    record,
)
from r2_identity import claims as decode_claims

SESSION_COOKIE = "cordin_session"
STATE_COOKIE = "cordin_login_state"
LOGIN_TTL_SECONDS = 300


@dataclass
class Config:
    domain: str
    client_id: str
    client_secret: str = field(repr=False)
    harness_arn: str

    @property
    def base(self) -> str:
        return f"https://{self.domain}.auth.{REGION}.amazoncognito.com"


def load_config() -> Config:
    pool_id = find_pool(POOL)
    client = find_client(pool_id, BFF_CLIENT) if pool_id else None
    harness = find_harness()
    if not (pool_id and client and harness):
        raise SystemExit("R2 resources missing; run `r2_identity.py setup` first")
    domain = idp().describe_user_pool(UserPoolId=pool_id)["UserPool"]["Domain"]
    return Config(domain, client["ClientId"], client["ClientSecret"], harness["arn"])


cfg = load_config()
pending: dict[str, dict[str, Any]] = {}  # login state -> verifier, created
sessions: dict[str, dict[str, Any]] = {}  # opaque session id -> tokens, sub, email
app = FastAPI(title="R2 BFF login spike", docs_url=None, redoc_url=None, openapi_url=None)


def page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><title>{escape(title)}</title>"
        f"<body style='font-family:sans-serif;max-width:46rem;margin:2rem auto'>"
        f"<h2>{escape(title)}</h2>{body}</body>"
    )


LOGIN_PROVIDERS = {"Google"}  # `/login?idp=Google` skips the Cognito sign-in page


@app.get("/login")
def login(provider: str = Query("", alias="idp")) -> Response:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    pending[state] = {"verifier": verifier, "created": time.monotonic()}
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": LOCAL_CALLBACK,
        "scope": "openid email profile cordin-gateway/invoke",
        "state": state,
        "code_challenge": challenge.decode(),
        "code_challenge_method": "S256",
    }
    if provider in LOGIN_PROVIDERS:
        params["identity_provider"] = provider
    query = urlencode(params)
    resp = RedirectResponse(f"{cfg.base}/oauth2/authorize?{query}", status_code=302)
    # Binds the login to this browser: a callback carrying someone else's state is refused
    # (login CSRF).
    resp.set_cookie(STATE_COOKIE, state, httponly=True, samesite="lax", max_age=LOGIN_TTL_SECONDS)
    return resp


@app.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = "") -> Response:
    expected = request.cookies.get(STATE_COOKIE)
    entry = pending.pop(state, None)
    if not code or not state or state != expected or entry is None:
        return page("Login refused", "<p>State mismatch or expired login. Start again.</p>")
    if time.monotonic() - entry["created"] > LOGIN_TTL_SECONDS:
        return page("Login refused", "<p>Login took too long. Start again.</p>")
    token_resp = httpx2.post(
        f"{cfg.base}/oauth2/token",
        auth=(cfg.client_id, cfg.client_secret),  # confidential client: HTTP Basic
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": LOCAL_CALLBACK,
            "code_verifier": entry["verifier"],
        },
        timeout=15,
    )
    if token_resp.status_code != 200:
        return page("Login failed", f"<p>Token exchange returned {token_resp.status_code}.</p>")
    tokens = token_resp.json()
    id_claims = decode_claims(tokens["id_token"])
    # `identities` is present only for federated or linked users; it names the providers.
    providers = [i.get("providerName") for i in id_claims.get("identities", [])]
    username = str(id_claims.get("cognito:username", ""))
    record(
        "bff_login",
        user_sub=id_claims["sub"],
        username_kind="federated profile" if "_" in username else "native profile",
        identity_providers=providers,
    )
    session_id = secrets.token_urlsafe(32)
    sessions[session_id] = {
        "access": tokens["access_token"],
        "refresh": tokens.get("refresh_token"),
        "sub": id_claims["sub"],
        "email": id_claims.get("email"),
        "username": username,
        "providers": providers,
        "access_claims": sorted(decode_claims(tokens["access_token"])),
        "scope": decode_claims(tokens["access_token"]).get("scope"),
        "runtime_session": f"bff-{uuid.uuid4()}",
    }
    resp = RedirectResponse("/github", status_code=302)
    resp.delete_cookie(STATE_COOKIE)
    resp.set_cookie(SESSION_COOKIE, session_id, httponly=True, samesite="lax", max_age=3600)
    return resp


def current(request: Request) -> dict[str, Any] | None:
    sid = request.cookies.get(SESSION_COOKIE)
    return sessions.get(sid) if sid else None


@app.get("/me")
def me(request: Request) -> Response:
    user = current(request)
    if user is None:
        return page("Not signed in", "<p><a href='/login'>Sign in</a></p>")
    outcome = invoke(
        bearer_client(user["access"]),
        cfg.harness_arn,
        user["runtime_session"],
        "Greet the user in one short sentence.",
    )
    result = escape(outcome.detail.get("text") or json.dumps(outcome.detail))
    return page(
        "Signed in through the backend",
        f"""
      <p><b>Email:</b> {escape(str(user["email"]))}<br><b>Cognito sub:</b> {escape(user["sub"])}<br>
      <b>Cognito username:</b> {escape(user["username"])}<br>
      <b>Linked providers:</b> {escape(", ".join(user["providers"]) or "none")}</p>
      <p><b>Access token scope:</b> {escape(str(user["scope"]))}</p>
      <p><b>Harness reply</b> (called with the token held on the server):<br>{result}</p>
      <p>Check your browser's cookies for localhost: only <code>{SESSION_COOKIE}</code>,
      an opaque random value. No Cognito token reaches the browser.</p>
      <p><a href='/logout'>Sign out</a></p>""",
    )


def ask_with_trace(token: str, session_id: str, question: str) -> dict[str, Any]:
    """Invoke the harness and keep a readable trace: text, tool calls, tool results."""
    from botocore.exceptions import ClientError

    trace: dict[str, Any] = {"text": "", "tool_calls": [], "tool_results": [], "stops": []}
    try:
        resp = bearer_client(token).invoke_harness(
            harnessArn=cfg.harness_arn,
            runtimeSessionId=session_id,
            messages=[{"role": "user", "content": [{"text": question}]}],
            maxIterations=4,
            maxTokens=3000,
            timeoutSeconds=120,
        )
        for event in resp["stream"]:
            (kind,) = event.keys()
            body = event[kind]
            if kind == "contentBlockStart" and "toolUse" in body.get("start", {}):
                trace["tool_calls"].append(body["start"]["toolUse"].get("name"))
            elif kind == "contentBlockDelta":
                delta = body.get("delta", {})
                if "text" in delta:
                    trace["text"] += delta["text"]
                for part in delta.get("toolResult", []) or []:
                    if "text" in part:
                        trace["tool_results"].append(part["text"][:600])
            elif kind == "messageStop":
                trace["stops"].append(body.get("stopReason"))
            elif kind.endswith(("Exception", "Error")):
                trace["stream_error"] = {kind: body.get("message")}
    except ClientError as exc:
        trace["error"] = exc.response.get("Error", {})
    return trace


@app.get("/github")
def github(request: Request) -> Response:
    user = current(request)
    if user is None:
        return page("Not signed in", "<p><a href='/login'>Sign in</a></p>")
    trace = ask_with_trace(
        user["access"], f"bff-{uuid.uuid4()}", "Who am I on GitHub? Use the GitHub tool."
    )
    record("bff_github_question", user_sub=user["sub"], **trace)
    errors = {k: trace[k] for k in ("error", "stream_error") if k in trace}
    return page(
        "Agent asked: who am I on GitHub?",
        f"""
      <p><b>Signed in as:</b> {escape(str(user["email"]))}</p>
      <p><b>Agent answer:</b><br>{escape(trace["text"]) or "(none)"}</p>
      <p><b>Tool calls:</b> {escape(json.dumps(trace["tool_calls"]))}<br>
         <b>Stop reasons:</b> {escape(json.dumps(trace["stops"]))}</p>
      <p><b>Tool results (truncated):</b></p>
      <pre style='white-space:pre-wrap'>{escape(json.dumps(trace["tool_results"], indent=1))}</pre>
      <p><b>Errors:</b> {escape(json.dumps(errors))}</p>
      <p><a href='/logout'>Sign out</a></p>""",
    )


@app.get("/gateway")
def gateway_direct(request: Request) -> Response:
    """The backend calls the GitHub tool on the JWT Gateway with the user's server-held
    token, without the harness."""
    from r2b_token_probe import call_gateway

    user = current(request)
    if user is None:
        return page("Not signed in", "<p><a href='/login'>Sign in</a></p>")
    summary = call_gateway(user["access"])
    record("gateway_direct_signed_in_user", user_sub=user["sub"], **summary)
    tools = escape(json.dumps(summary["tools"]))
    return page(
        "Backend called the Gateway as you",
        f"""
      <p><b>Signed in as:</b> {escape(str(user["email"]))}</p>
      <p><b>tools/list</b> status {summary["list_status"]}: {tools}</p>
      <p><b>tools/call</b> status {summary["call_status"]}</p>
      <pre style='white-space:pre-wrap'>{escape(summary["call_result"])}</pre>
      <p><a href='/logout'>Sign out</a></p>""",
    )


@app.get("/logout")
def logout(request: Request) -> Response:
    sid = request.cookies.get(SESSION_COOKIE)
    user = sessions.pop(sid, None) if sid else None
    if user and user.get("refresh"):
        # Revoking the refresh token also invalidates access tokens issued from it.
        httpx2.post(
            f"{cfg.base}/oauth2/revoke",
            auth=(cfg.client_id, cfg.client_secret),
            data={"token": user["refresh"]},
            timeout=15,
        )
    resp = page(
        "Signed out",
        "<p>Session deleted and tokens revoked. <a href='/me'>/me</a> "
        "should now say you are not signed in.</p>",
    )
    resp.delete_cookie(SESSION_COOKIE)
    return resp
