# ADR-0013: Knowledge connectors

- **Status:** Accepted. Extends ADR-0004a (connectors), ADR-0005 (pins, mutable
  dependencies) and ADR-0006 (metering).
- **Date:** 2026-12-26
- **Evidence level:** Validated (offline tests; spike and live test,
  `docs/research/task-12/findings-12.md`, F79–F93)
- **Related tasks:** Task 12

## Context

Agents need to answer from a team's own files. Bedrock offers a Managed Knowledge Base:
AWS runs parsing, embeddings, the index and reranking, and bills storage ($5 per GB of
raw data a month) and searches ($1 per 1,000). AgentCore Gateway exposes one as a
built-in connector target.

## Decision

1. **A knowledge connector is a workspace connector of kind `knowledge`,** with one
   operation, `Retrieve`. Only an owner creates or deletes it. Versions pin it, Cedar
   permits it per version, and the kill switch and audit log apply.
2. **One knowledge base per connector,** named `cordin-<stage>-<connector>`, so
   workspaces never share an index. It has one custom data source; files are sent inline,
   and nothing goes to S3.
3. **The gateway target fixes everything except the query text:** the knowledge base and 5
   results. A caller's other arguments are refused (F82).
4. **Owners and builders upload** PDF, DOCX, TXT, Markdown or HTML through Cordin's API,
   at most 4 MB a file (F79). The content must match the extension.
5. **Limits:** 20 MB per workspace (at most $0.10 a month of storage) and 100 documents
   per connector, held by DynamoDB conditions so concurrent uploads cannot pass them.
6. **Results are rewritten by the tool filter** to passage, file name, score and page. A
   failed search is replaced by a fixed message, because AWS's errors name the account and
   the knowledge base (F83).
7. **IAM:** the gateway role may `Retrieve` only knowledge bases tagged
   `cordin:knowledge=<stage>` (F84). The knowledge bases' own role has no permissions.
8. **Each search is charged 1,000 micro-USD,** and a run reserves one per model step.
   Storage is not metered; the cap bounds it.
9. **Documents are a mutable dependency** (ADR-0005): a published version searches what
   is there now.
10. **Deleting** removes the target, then asks AWS to delete the knowledge base without
    waiting (about 4 minutes, F86).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Customer-managed knowledge base with a vector store | More to run and pay for; OpenSearch Serverless bills even when idle |
| One knowledge base for all workspaces, filtered by metadata | One filter mistake shows another workspace's text |
| Agentic retrieval | Costs more, and its IAM action cannot be limited to one knowledge base |
| Files in S3, then sync | A bucket to secure and a sync to wait for; inline upload is enough at this size |
| Crawl websites | Owner's choice: file uploads only. Web connectors read listed sites (ADR-0012) |

## Evidence

`docs/research/task-12/findings-12.md`.

## Consequences

- Anyone who can run an agent can get any text in the knowledge connectors it lists. There
  are no per-document permissions.
- Text in documents is untrusted input to the model and can carry instructions.
- Scanned PDFs without a text layer are not searchable: image extraction is off.
- Each knowledge connector uses one of the shared gateway's 100 targets.

## Open uncertainties

- Retrieval quality on real documents.
- Whether storage has a minimum charge: none showed in Cost Explorer a day after the spike.
- A failed search's replacement message is tested offline only.

## Acceptance test

- `backend/tests/db/test_knowledge_api.py`, `tests/unit/test_knowledge.py`
- `infra/tests/test_tool_filter.py`, `test_tools_stack.py`
- Live: `backend/spikes/t12_knowledge.py`, `t12_product.py`
