# Task 5b runbook: browser sign-in and sessions

The backend is a backend-for-frontend (ADR-0003 decision 2). Browsers sign in through
Cognito Managed Login and then hold only an opaque cookie. Cognito tokens stay in the
session record in DynamoDB.

## Routes

| Route | What it does |
|---|---|
| `GET /auth/login?return_to=/path` | Stores a one-time login (`state`, PKCE verifier, OIDC nonce; 10 minutes) and redirects to Cognito. Sets `__Host-cordin_login`. |
| `GET /auth/callback` | Checks `state` against the cookie, consumes it, exchanges the code, verifies the ID and access tokens, creates a session with a new random ID, sets `__Host-cordin_session`, redirects (303) to `return_to` (same-site paths only). |
| `GET /v1/me` | The signed-in user, their tenant, session expiry and the CSRF token. |
| `POST /auth/logout` | Needs `X-CSRF-Token`. Deletes the session, revokes the refresh token at Cognito, clears the cookie, returns `logout_url` (opening it also ends Cognito's own sign-in session). |

Every other `/v1` route takes the caller from the session. `POST`, `PUT`, `PATCH` and
`DELETE` also need `X-CSRF-Token`. The `X-Dev-Tenant-Id` header no longer exists. Until
Task 5d adds workspaces, each user has a personal tenant `u-<cognito sub>`.

## Session rules

| Rule | Value | Where |
|---|---|---|
| Cookie | `__Host-cordin_session`, Secure, HttpOnly, SameSite=Lax, Path=/, no Domain | `api/auth.py` |
| Stored key | SHA-256 of the cookie value; the value itself is never stored | `repositories/sessions.py` |
| Idle timeout | 8 hours (`CORDIN_SESSION_IDLE_MINUTES`) | `services/auth.py` |
| Absolute timeout | 7 days, the refresh token's lifetime (`CORDIN_SESSION_ABSOLUTE_HOURS`) | `services/auth.py` |
| Access token refresh | When less than 60 s is left, at `/oauth2/token`; the rotated refresh token is saved with a version-checked write | `services/auth.py` |
| Refresh refused by Cognito | Session deleted, `401 session_ended` (user disabled, token revoked) | `services/auth.py` |
| Cognito unreachable | `503 auth_unavailable`; the session is kept | `services/auth.py` |
| Logs | SDK and HTTP-client loggers capped at WARNING (botocore DEBUG prints DynamoDB items) | `core/logging.py` |

## Run locally against the deployed AuthStack

Terminal 1:
```powershell
cd backend
uv run python scripts/dynamodb_local.py run --port 8001
```

Terminal 2:
```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python scripts/auth_env.py | Out-String | Invoke-Expression   # CORDIN_AUTH_* (identifiers only)
$env:CORDIN_DYNAMODB_ENDPOINT_URL = "http://127.0.0.1:8001"
uv run python -c "from cordin.core.config import Settings; from cordin.integrations.dynamodb import create_dynamodb_client; from cordin.repositories.table import create_table; s=Settings(); create_table(create_dynamodb_client(s), s.dynamodb_table)"
uv run uvicorn cordin.main:create_app --factory --no-access-log --host 127.0.0.1 --port 8000
```

The backend reads the app client's secret from Cognito at startup (needs
`cognito-idp:DescribeUserPoolClient`). Use `http://localhost:8000`, not `127.0.0.1`: the
Cognito callback URL is `localhost`, and the cookie belongs to the host that set it.

Open `http://localhost:8000/auth/login?return_to=/v1/me`, then sign up or sign in.

## Live probe (refresh rotation and revocation)

Ends the newest local session and checks real Cognito behaviour with its refresh token.
Results go to `docs/research/task-05/live-session-probe.jsonl`.

```powershell
uv run python scripts/live_session_probe.py
```

## Tests

`tests/db/test_auth_flow.py` runs the whole flow offline: the production HTTP client and
token verification against `tests/support/auth.py` (a fake Cognito that signs RS256
tokens, binds codes to PKCE and rotates refresh tokens), with sessions in DynamoDB Local.

## Google sign-in and linking (Task 5c)

| Route | What it does |
|---|---|
| `GET /auth/login?provider=google` | Straight to Google (skips Cognito's page). A first Google sign-in is its own account (`google_<id>` profile). |
| `GET /v1/me/identities` | `{"password": bool, "google": bool}` for this account. |
| `POST /v1/me/identities/google?return_to=/path` | Needs CSRF. Returns `redirect_url`; navigate to it. Google signs in, and `/auth/callback` links that Google identity to the signed-in account. No new session: the current one continues. |
| `DELETE /v1/me/identities/google` | Needs CSRF. Unlinks Google and clears `custom:google_email`. The next Google sign-in is a new, separate account (R2c F20, F21). |

Linking rules (`services/auth.py`):
- The callback must arrive in the same browser session that started linking.
- The Google profile is deleted and linked only if it was created by this very sign-in
  (status `EXTERNAL_PROVIDER`, created after linking started). A Google account that
  already has its own Cordin account is never deleted: `409 link_refused`.
- The linking sign-in's tokens are revoked; it never becomes a session.
- Google-only accounts cannot link or unlink Google (`409`).
- Google's email maps only to `custom:google_email` (AuthStack), so a linked sign-in
  leaves the account's email and password sign-in unchanged (R2c F19).

The backend needs `cognito-idp:AdminGetUser`, `AdminDeleteUser`,
`AdminLinkProviderForUser`, `AdminDisableProviderForUser` and
`AdminDeleteUserAttributes` on the pool, plus `DescribeUserPoolClient` (Task 15 IAM).
`scripts/auth_env.py` also sets `CORDIN_AUTH_GOOGLE_ENABLED` from the stack output.
