<div align="center">

# Cordin AI

**Build, test, approve, publish and roll back AI agents, with tools that act as the person who runs them.**

[![CI](https://github.com/CodeGovindz/cordin-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/CodeGovindz/cordin-ai/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API--first-009688?logo=fastapi&logoColor=white)
![AWS CDK](https://img.shields.io/badge/infra-AWS%20CDK-FF9900?logo=amazonwebservices&logoColor=white)
![Amazon Bedrock AgentCore](https://img.shields.io/badge/runtime-Bedrock%20AgentCore-232F3E?logo=amazonwebservices&logoColor=white)
![mypy strict](https://img.shields.io/badge/types-mypy%20strict-2A6DB2)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
![uv](https://img.shields.io/badge/packaging-uv-DE5FE9)
![Status](https://img.shields.io/badge/status-v1%20in%20development-yellow)

[Architecture](docs/architecture.md) · [Plan](docs/plan.md) · [Decisions (ADRs)](docs/adr) · [Runbooks](docs/runbooks) · [Research](docs/research)

</div>

---

## What is Cordin AI?

Cordin AI is a multi-tenant platform for teams that want to put AI agents into real work
safely. A builder describes an agent (instructions, model, limits, tools). The team tests
it, publishes an immutable version, optionally has it approved by another owner, and can
roll back to the previous version in seconds. Published agents are called over an API,
by signed-in members or with scoped API keys.

The hard part of agents at work is **access**: which tools an agent may call, and with
whose credentials. Cordin's answer:

- **Shared tools** (a team's own HTTP API with one key) go through a gateway where each
  agent version is allowed exactly the operations it was published with.
- **Personal tools** (a member's own GitHub) act as the member who runs the agent, with
  that member's own account. Members connect accounts on a consent page, and a consent
  link only ever works for the person it was created for.

Agents run on [Strands Agents](https://strandsagents.com) and
[Amazon Bedrock AgentCore](https://aws.amazon.com/bedrock/agentcore/) Harness. The API
speaks in product terms (agents, versions, deployments, connectors), not in AWS terms.

> **Status:** v1 is in active development, API-first. The API is hosted at
> `https://api.cordin.tech`, where sign-up is by invitation. There is no web UI yet; the API is
> documented with OpenAPI at `/docs` when the backend runs locally.

## Highlights

| Area | What works today |
|---|---|
| **Agents** | Draft specs with optimistic concurrency (ETag / `If-Match`), model registry with prices, limits on tokens, iterations and time |
| **Test chat** | Streaming test runs (Server-Sent Events) against the draft on a local Strands runner |
| **Conversations and memory** | Private multi-turn conversations that carry on across publishes; opt-in long-term memory per member and agent on AgentCore Memory, which members can see and delete ([findings](docs/research/task-13/findings-13.md)) |
| **Publishing** | Immutable versions; builds on AgentCore Harness in a durable background worker (about 4 minutes, one harness per deployment); approval by a second owner (optional per workspace) |
| **Rollback** | A pointer flip: **v1 answered again 11.6 s after rolling back a bad v2** (measured live, [findings](docs/research/task-09/findings-9.md)) |
| **Invoke** | Members of any role, or API keys (`ck_…`, hashed at rest, scoped to listed agents, expiring) |
| **Shared-credential connectors** | Upload an OpenAPI 3 document plus an API key; each edit is a new immutable revision; versions pin revisions; SSRF checks on server addresses |
| **Knowledge connectors** | Upload PDF, DOCX or text files; agents search them through Amazon Bedrock Managed Knowledge Bases, one per connector ([findings](docs/research/task-12/findings-12.md)) |
| **Web connectors** | An owner lists hosts; agents read their pages through Cordin's own fetch function, which checks every redirect ([findings](docs/research/task-11/findings-11.md)) |
| **Per-user connectors** | GitHub (read-only) through a token-exchange gateway and a managed consent page; **a consent link opened by another member is refused** ([findings](docs/research/task-10b/findings-10b.md)) |
| **Tool permissions** | Exact tool selectors per version, plus a Cedar policy per version on the gateway (default deny) |
| **Evaluation gate** | Test cases run against each new version before it can go live; a failure holds it until an owner overrides with an audited reason. AgentCore Evaluations adds quality scores, and each deployment has one report ([findings](docs/research/task-14/findings-14.md)) |
| **Drift detection** | Compares what AWS runs with each deployment's manifest; out-of-band changes block publishing |
| **Run history** | An agent's runs, newest first; for agents that record them, the message, answer and tool calls for 30 days, readable only by the person who ran it ([ADR-0018](docs/adr/0018-run-history.md)) |
| **Budgets** | Estimated spend per platform, user, workspace and API key; reserve-then-settle; active-run and rate limits |
| **Audit** | Every governance change is written in the same transaction as the change; owners read the log |
| **Multi-tenancy** | Workspaces with owner / builder / viewer roles and invites; a cross-tenant security suite covers every `/v1` route |
| **Hosting** | Serverless on AWS: the API on Lambda behind API Gateway with streaming, a publish worker fed by a queue, separate least-privilege roles, a daily drift check ([ADR-0017](docs/adr/0017-hosting-on-lambda.md), [findings](docs/research/task-15/findings-15.md)) |

## Architecture

```mermaid
flowchart LR
    U["Member (browser)"] -->|session cookie| API["Cordin API<br/>FastAPI · BFF"]
    K["API client"] -->|API key| API
    API -->|sign-in| COG["Amazon Cognito"]
    API -->|records| DB["DynamoDB<br/>single table"]
    API -->|builds and invokes| H["AgentCore Harness<br/>one per agent"]
    H -->|agent's own IAM role| GW1["Tool gateway (IAM)<br/>Cedar per version"]
    H -->|member's exchanged token| GW2["Per-user gateway (JWT)"]
    GW1 --> API1["Team APIs<br/>shared key"]
    GW2 --> GH["GitHub<br/>member's own account"]
    CP["Consent page"] -->|binds consent to the signed-in member| GW2
    H --> BR["Amazon Bedrock models"]
```

- **The browser never holds a token.** The backend is a backend-for-frontend: Cognito
  tokens stay on the server, and the browser gets an opaque session cookie.
- **A leaked token does not cross workspaces.** Most agents accept no token at all, only
  the backend's AWS sign-in; agents with personal tools require a claim naming their
  workspace. The backend runs under its own role
  ([ADR-0016](docs/adr/0016-backend-role-and-harness-sign-in.md)).
- **Each published agent has its own least-privilege IAM role**, created inside a
  permissions boundary.
- **Every decision is recorded** with its alternatives, evidence and acceptance test.
  [ADR-0001](docs/adr) to ADR-0018 cover the stack, versioning, identity, gateways,
  governance, budgets, API keys, the runner, publishing and hosting.

## Security by design

- Users never hold a token an agent's runtime accepts, and the per-user gateway refuses
  the tokens the backend holds for members: only exchanged tokens reach personal tools
  ([ADR-0003](docs/adr/0003-identity-and-delegated-access.md)).
- The runner never sends per-call overrides, so a backend bug cannot widen an agent's
  tools at run time ([ADR-0004](docs/adr/0004-gateway-topology-and-connectors.md)).
- Secrets never pass through code, environment variables, the database or logs. Client
  secrets are copied AWS-to-AWS; OAuth app secrets are entered by the owner with a
  prompt that does not echo.
- Infrastructure is checked by [cdk-nag](https://github.com/cdklabs/cdk-nag) on every CI
  run; an unacknowledged finding fails the build.
- The AWS account ID never appears in the repository; spike results are redacted.

## Tech stack

| Layer | Choice |
|---|---|
| API | Python 3.12, FastAPI, Pydantic v2 |
| Agents | Strands Agents (local runner), Amazon Bedrock AgentCore Harness (published) |
| Models | Amazon Bedrock (Amazon Nova 2 Lite, Nova Micro) |
| Identity | Amazon Cognito (Managed Login, Google federation, token exchange) |
| Tools | AgentCore Gateway (MCP), Cedar policies, AgentCore Identity, Consent Portal |
| Data | DynamoDB (single table; DynamoDB Local in tests) |
| Infrastructure | AWS CDK (Python), cdk-nag |
| Quality | pytest, mypy (strict), Ruff, pre-commit, GitHub Actions |

## Repository layout

```
backend/     FastAPI service: domain, repositories, services, runners, API (uv project)
  spikes/    live AWS experiments behind the findings in docs/research
  scripts/   local tooling (DynamoDB Local, environment, secret setup)
infra/       AWS CDK app: auth, agents, tool gateways, per-user tools (uv project)
docs/        architecture, plan, ADRs, runbooks, research findings
```

## Getting started

### Prerequisites

- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 for you)
- Java 17, for DynamoDB Local in the tests
- For anything that runs agents: an AWS account with Amazon Bedrock model access, and
  Node.js for the CDK CLI

### Run the tests (no AWS account needed)

```bash
cd backend
uv sync
uv run python scripts/dynamodb_local.py install   # once
uv run pytest                                     # tests that spend AWS money are excluded
```

```bash
cd infra
uv sync
uv run pytest                                     # CDK template and security-rule tests
```

### Run the API locally

```bash
cd backend
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
# open http://localhost:8000/docs
```

Sign-in, publishing and tools need the AWS stacks. The runbooks walk through each step,
from [AWS access](docs/runbooks/task-02-aws-access.md) to
[publishing on AgentCore](docs/runbooks/task-09-publishing-agentcore.md) and
[connectors](docs/runbooks/task-10-connectors.md).

## API at a glance

| Area | Endpoints |
|---|---|
| Sign-in | `GET /auth/login`, `GET /auth/callback`, `POST /auth/logout`, `GET /v1/me` |
| Workspaces | `/v1/workspaces`, members, invites, settings, budget, usage, audit |
| Agents | `/v1/agents` (CRUD), `POST /v1/agents/{id}/test-chat` |
| Publishing | `/v1/agents/{id}/versions`, `/test-cases`, `/deployments`, `approve`, `reject`, `override`, `report`, `rollback`, `drift` |
| Running | `POST /v1/agents/{id}/invoke` (JSON or SSE), `GET /v1/agents/{id}/runs`, `GET /v1/runs/{id}`, `/transcript` |
| Conversations | `/v1/agents/{id}/conversations`, `/v1/agents/{id}/memory` |
| Access | `/v1/workspaces/{ws}/api-keys` |
| Tools | `/v1/workspaces/{ws}/connectors` (revisions, key, documents), `/v1/workspaces/{ws}/catalog` |

## Contributing

This is an early-stage project. Issues with questions, bugs or ideas are welcome.
Please open an issue before sending a pull request.

## License

Cordin AI is licensed under the [Apache License, Version 2.0](LICENSE).
Copyright 2026 Govind Sharma. See [NOTICE](NOTICE).

## Author

Built by **Govind Sharma** · [LinkedIn](https://www.linkedin.com/in/govind--sharma/) · [GitHub](https://github.com/CodeGovindz)
