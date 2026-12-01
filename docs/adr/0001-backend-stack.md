# ADR-0001: Backend stack and engineering baseline

- **Status:** Accepted
- **Date:** 2026-12-01
- **Evidence level:** Validated (tests in `backend/tests/unit/`)
- **Related tasks:** Task 1

## Context

Cordin AI is an API-first, multi-tenant platform. The backend must stream responses
(Server-Sent Events, Task 4), run on low-cost AWS serverless compute (Task 15), and be
maintained by one developer at 5–10 hours a week. Strands Agents and the AgentCore SDKs
are most mature in Python.

## Decision

| Concern | Choice |
|---|---|
| Language | Python 3.12 (pinned `>=3.12,<3.13` until dependencies are verified on 3.13) |
| Web framework | FastAPI on Starlette 1.x, served by uvicorn |
| Configuration | pydantic-settings, `CORDIN_` prefix, frozen, no implicit `.env` loading |
| Packaging and locking | uv with `uv.lock`; CI installs with `uv sync --locked` |
| Lint and format | ruff (includes bandit `S` and blind-except `BLE` rules) |
| Types | mypy `strict` with the pydantic plugin |
| Tests | pytest, warnings treated as errors; Starlette test client on `httpx2` |
| Logging | stdlib logging, one JSON object per line on stdout |
| Middleware | Pure ASGI (not `BaseHTTPMiddleware`) so streaming responses and context variables pass through |
| CI | GitHub Actions, actions pinned to commit SHAs, read-only token |
| Local hooks | pre-commit; Python hooks call `uv run` so versions match the lockfile |

Error responses always use one shape:
`{"error": {"code", "message", "request_id", "details"}}`. `code` is stable; internal
detail is logged, never returned.

AWS-spending tests carry `@pytest.mark.aws` and are excluded by default
(`-m "not aws"` in pytest config). They run only when started manually.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| TypeScript (Node) backend | Strands harness export and AgentCore samples are Python-first; user chose Python. |
| Django / DRF | Heavier; async streaming and OpenAPI are less direct than FastAPI. |
| structlog | Extra dependency; stdlib plus a 40-line formatter covers our needs. |
| `BaseHTTPMiddleware` | Known to interfere with streaming bodies and context variables. |
| Poetry / pip-tools | uv is faster and handles the Python toolchain too. |

## Evidence

- `filterwarnings = error` surfaced that Starlette 1.10 deprecates `httpx` for its test
  client in favour of `httpx2`. We switched the dependency rather than silencing the warning.
- Request-ID duplication (handler and middleware both setting the header) was caught by
  `test_errors_share_one_shape` and fixed by replacing, not appending, the header.

## Consequences

- Strict typing and warnings-as-errors slow early changes slightly and catch upstream
  deprecations immediately.
- Client-supplied `X-Request-ID` values are accepted only if they match
  `[A-Za-z0-9._-]{8,128}`; anything else is replaced, preventing log injection.

## Open uncertainties

- Lambda streaming path for SSE (Lambda Web Adapter + Function URL) is unproven; Task 15 spike.

## Acceptance test

`backend/tests/unit/test_errors.py`, `test_health.py`, `test_config.py`, `test_logging.py`.
