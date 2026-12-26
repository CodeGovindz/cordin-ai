# Task 12 runbook: knowledge connectors

Design: [ADR-0013](../adr/0013-knowledge-connectors.md). Live results:
[findings-12](../research/task-12/findings-12.md).

## Deploy

```powershell
cd infra
npx cdk diff cordin-dev-tool-filter cordin-dev-tools --exclusively --profile cordin-dev
npx cdk deploy cordin-dev-tool-filter cordin-dev-tools --exclusively --profile cordin-dev
```

The backend needs `CORDIN_KNOWLEDGE_ROLE_ARN`. `scripts/auth_env.py --agentcore` sets it
from the stack's `KnowledgeRoleArn` output. Without it, creating a knowledge connector
returns `503 knowledge_unavailable`.

## Using them

An owner creates the connector (about 15 s):

```json
POST /v1/workspaces/{ws}/connectors
{"name": "Office handbook", "description": "Leave and parking rules", "knowledge": true}
```

An owner or builder uploads files. The request body is the file itself:

```powershell
PUT /v1/workspaces/{ws}/connectors/{id}/documents/leave.pdf
```

`GET …/documents` lists them with AWS's indexing status. `STARTING` and `IN_PROGRESS`
mean not yet searchable; the first upload to a new connector takes about 2 minutes, later
ones seconds. `DELETE …/documents/{name}` removes one from search within seconds.
Uploading the same name replaces it.

An agent lists the connector and is published as usual:

```json
"tools": [{"connector_id": "<id>", "operations": ["Retrieve"]}]
```

The description of the connector is what tells the model what is in it.

## Limits

| Limit | Value |
|---|---|
| File types | PDF, DOCX, TXT, Markdown, HTML |
| File size | 4 MB |
| Documents per connector | 100 |
| Documents per workspace | 20 MB in all (`409 storage_limit_reached`) |
| Passages per search | 5 |

## What exists in AWS

| Resource | Name |
|---|---|
| Knowledge base per connector (tagged `cordin:knowledge=dev`) | `cordin-dev-con-<24 hex>` |
| Its data source | `uploads` |
| Role of the knowledge bases (no permissions) | `cordin-dev-knowledge` |

Cost: $5 per GB of documents a month and $1 per 1,000 searches. A knowledge base with no
documents and no searches showed no charge. Deleting a connector asks AWS to delete its
knowledge base, which takes about 4 minutes. If one is left in `DELETE_UNSUCCESSFUL`,
delete it in the console, or it keeps being billed.

## Live test

```powershell
cd backend
$env:AWS_PROFILE = "cordin-dev"
uv run python spikes/t12_product.py run   # about 20 minutes; deletes what it creates
```

No browser sign-in is needed: it runs with the invoker's machine token.
