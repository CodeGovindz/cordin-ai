# Runbook: run and check the API locally (Task 1)

All commands run in PowerShell from `cordin-ai\backend`.

## One-time setup

```powershell
uv sync                         # creates .venv with Python 3.12 and locked dependencies
cd ..; uv run --directory backend pre-commit install; cd backend
```

If uv warns about hardlinks (the repo and uv cache are on different drives), set
`$env:UV_LINK_MODE = "copy"` in your PowerShell profile.

## Checks (the same ones CI runs)

```powershell
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```

## Start the server

```powershell
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

`--no-access-log` disables uvicorn's access log; `cordin.access` writes one JSON line
per request instead, including the request ID.

## Demo

```powershell
curl.exe -i http://127.0.0.1:8000/health
# 200, {"status":"ok","service":"cordin-api","version":"0.1.0"}, x-request-id header

curl.exe -i http://127.0.0.1:8000/does-not-exist
# 404, {"error":{"code":"not_found",...,"request_id":"<same as header>"}}

curl.exe -i -H "x-request-id: my-trace-0001" http://127.0.0.1:8000/health
# the response echoes my-trace-0001
```

Interactive docs: http://127.0.0.1:8000/docs (disabled when `CORDIN_ENV=prod`).

## Configuration

| Variable | Values | Default |
|---|---|---|
| `CORDIN_ENV` | `dev`, `test`, `prod` | `dev` |
| `CORDIN_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | `INFO` |
| `CORDIN_SERVICE_NAME` | 1–64 chars | `cordin-api` |

Invalid values stop the app at startup with a validation error.
