<div align="center">

# Cordin AI

**Decide what your AI agents can touch.**

Build, test, approve, publish and roll back AI agents on AWS. Each version can call only the tools you allowed.

[![CI](https://github.com/CodeGovindz/cordin-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/CodeGovindz/cordin-ai/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![Amazon Bedrock AgentCore](https://img.shields.io/badge/agents-Bedrock%20AgentCore-232F3E?logo=amazonwebservices&logoColor=white)
![AWS CDK](https://img.shields.io/badge/infra-AWS%20CDK-FF9900?logo=amazonwebservices&logoColor=white)

[Website](https://cordin.tech) · [API](https://api.cordin.tech) · [Request access](mailto:govindsharma2022btech@jklu.edu.in?subject=Cordin%20access%20request)

</div>

---

## What is Cordin AI?

Cordin AI is a multi-tenant platform for teams that put AI agents into real work. You
describe an agent with its instructions, model, limits and tools. Your team tests it,
publishes a fixed version, approves it if you require that, and can roll it back. Your
app calls the published agent over an API.

The hard part of agents at work is access: which tools an agent may call, and with whose
credentials. Cordin answers both.

- **Team tools** use a key your team provides. Each agent version may call exactly the
  operations it was published with.
- **Personal tools** act as the member who runs the agent, using the account that member
  connected.

## From draft to live

```mermaid
flowchart LR
    D["Draft"] --> T["Publish and test"] --> A["Approve"] --> L["Live"]
    L -- roll back --> P["Previous version"]
```

1. **Draft.** Edit instructions, model, limits and tools while the live version keeps
   serving.
2. **Test.** Publishing builds an immutable version and runs its test cases. A failing
   version is held until an owner overrides it with a reason.
3. **Approve.** With approval on, an owner who did not publish the version signs off,
   and can try it with its real tools first.
4. **Go live.** Calls move to the new version. The one before it stays built.
5. **Roll back.** One request sends calls back. Nothing is rebuilt: in a live test, the
   previous version answered again 11.6 seconds after the rollback.

## Features

### Tools

| Tool | What the agent can do |
|---|---|
| **Your REST APIs** | Call the operations you pick from an OpenAPI 3 document. Each edit is a new revision, and a version stays on the revision it was published with |
| **Documents** | Search PDF, Word and text files you upload, using Amazon Bedrock Knowledge Bases |
| **Web pages** | Read pages on the hosts an owner listed. Every redirect is checked against the list |
| **Personal accounts** | Act as the running member, with the account they connected. GitHub is available today and is read-only: profile, public repositories and issues |

Owners can block a shared tool at once, for every version that uses it.

### Running agents

- Get one JSON answer or a live stream of events.
- Call from your app with an API key limited to the agents you list, with an expiry date.
- Keep multi-turn conversations, private to the member who started them.
- Turn on long-term memory per agent. Members can read and delete what it remembers.
- Turn on run history to keep each message, answer and tool call for 30 days. The person
  who ran the agent can read it, and owners can read runs made with API keys.

### Control

- **Workspaces** with owner, builder and viewer roles, and invites.
- **Budgets.** Monthly spend limits. A run reserves its highest possible cost first and
  is refused if that does not fit.
- **Limits** on tokens, steps and time per run, and on how many runs can start.
- **Audit log** of governance changes and who made them.
- **Drift detection.** If what runs in AWS no longer matches what was published,
  publishing is blocked until it is fixed.

## Architecture

```mermaid
flowchart LR
    M["Member"] -->|session cookie| API
    K["Your app"] -->|API key| API
    API["Cordin API<br/>FastAPI on Lambda<br/>behind API Gateway"]
    API --> COG["Amazon Cognito"]
    API --> DB["DynamoDB"]
    API --> Q["SQS"] --> W["Publish worker<br/>on Lambda"]
    W -->|builds| H["AgentCore Harness"]
    API -->|invokes| H
    H --> BR["Amazon Bedrock"]
    H -->|agent's IAM role| GW1["Tool gateway<br/>Cedar policy per version"]
    H -->|member's token| GW2["Personal tool gateway"]
    GW1 --> T1["REST APIs · documents · web pages"]
    GW2 --> GH["Member's own account<br/>GitHub today"]
    M -->|connects account| CP["Consent portal"] --> ID["AgentCore Identity"]
    GW2 -->|gets the member's account token| ID
```

## Security

- **The browser never holds a token.** Sign-in tokens stay on the server, and the
  browser gets an opaque session cookie.
- **Deny by default.** A tool call must be on the version's list and pass its Cedar
  policy.
- **Least privilege.** Each published agent has its own IAM role inside a permissions
  boundary.
- **Your account stays yours.** A connection belongs to the person who signed in on the
  consent portal to make it. API keys cannot use personal tools.
- **Secrets stay out** of code, environment variables, the database and logs. API keys
  are stored hashed and shown once.
- **Workspaces are isolated.** Automated tests try to cross from one workspace into
  another on every API route.

## Tech stack

| Layer | Technology |
|---|---|
| API | Python 3.12, FastAPI, Pydantic |
| Agents | Amazon Bedrock AgentCore Harness, Strands Agents |
| Models | Amazon Nova 2 Lite on Amazon Bedrock |
| Tools | AgentCore Gateway (MCP), AgentCore Identity, Cedar |
| Identity | Amazon Cognito with Google sign-in |
| Data | DynamoDB |
| Hosting | Lambda, API Gateway, SQS |
| Infrastructure | AWS CDK, cdk-nag |

## Using the API

Call a published agent with an API key:

```bash
curl https://api.cordin.tech/v1/agents/$AGENT_ID/invoke \
  -H "Authorization: Bearer $CORDIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"message": "Where is order 4417?"}'
```

```json
{
  "status": "succeeded",
  "version": 2,
  "text": "It left the warehouse this morning.",
  "cost_micro_usd": 412
}
```

The example response is shortened. Add `-H "Accept: text/event-stream"` to stream the
answer.

| Area | Endpoints |
|---|---|
| Sign-in | `/auth/login`, `/auth/logout`, `/v1/me` |
| Workspaces | `/v1/workspaces`: members, invites, settings, budget, usage, audit |
| Agents | `/v1/agents`, `/test-chat` |
| Publishing | `/v1/agents/{id}`: `/versions`, `/test-cases`, `/deployments`, `/rollback`, `/drift` |
| Running | `/v1/agents/{id}/invoke`, `/v1/agents/{id}/runs`, `/v1/runs/{id}` |
| Conversations | `/v1/agents/{id}/conversations`, `/v1/agents/{id}/memory` |
| Tools and keys | `/v1/workspaces/{ws}`: `/connectors`, `/catalog`, `/api-keys` |

Cordin is used through its API today. Sign-up is by invitation.

## Run it locally

With [uv](https://docs.astral.sh/uv/) installed:

```bash
cd backend
uv sync
uv run uvicorn cordin.main:create_app --factory --no-access-log --port 8000
```

API documentation is then at `http://localhost:8000/docs`. Sign-in, publishing and tools
need an AWS account.

## License

[Apache License 2.0](LICENSE). Copyright 2026 Govind Sharma. See [NOTICE](NOTICE).

Built by **Govind Sharma** · [LinkedIn](https://www.linkedin.com/in/govind--sharma/) · [GitHub](https://github.com/CodeGovindz)
