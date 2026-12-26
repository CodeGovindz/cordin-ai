# Task 12 findings: Managed Knowledge Bases behind a gateway connector

Run 2026-12-25 and 2026-12-26 in us-east-1. Raw results:
[measurements.jsonl](measurements.jsonl). Script: `backend/spikes/t12_knowledge.py`
(`run`, then `lag`). Everything it created was temporary and was deleted.

## Findings

**F79. Inline uploads to a custom data source work.** Text, Markdown, HTML, PDF and DOCX
were all indexed and searchable. A 4 MiB text file was indexed in 113 s. A 5 MiB file was
refused: "Request must be smaller than 6000000 bytes". Base64 adds a third, so the file
limit has to be about 4 MB, not the 5 MiB the field allows.

**F80. Indexing is slow once, then fast.** The first ingestion into a new knowledge base
took 60 to 113 s. Later small files in the same one took about 3 s.

**F81. The gateway connector works with Cedar.** The tool is `<target>___Retrieve` and
takes only `retrievalQuery.text`. Without a permit, a call was denied and the tool was not
listed.

**F82. A caller cannot widen a search.** Extra `knowledgeBaseId`,
`retrievalConfiguration`, `userContext` and `nextToken` arguments were each refused:
"cannot set parameter(s)".

**F83. Errors leak AWS identifiers; successful results do not.** Results held no account
ID, ARN or knowledge base ID. An access failure returned `DependencyFailedException` with
the account ID, role name and knowledge base ARN. Cordin must replace connector errors
before they reach the model.

**F84. The gateway role can be limited by tag.** With `bedrock:Retrieve` on
`knowledge-base/*` under `aws:ResourceTag`, an untagged knowledge base was refused and a
tagged one still answered. The change applied within 22 s.

**F85. Deletion reaches search within seconds.** `GetKnowledgeBaseDocuments` answered
`NOT_FOUND` 1.2 to 3.5 s after the delete call, and search stopped returning the text
about 4 s after that, in three out of three rounds, without coming back. A replaced
document returned only its new text as soon as it was `INDEXED`. The first run's search
1.3 s after `NOT_FOUND` found the deleted text for this reason.

**F86. Delete the knowledge base directly.** `DeleteKnowledgeBase` with its data source
still attached finished in 237 s. Deleting the data source first took about 9 minutes per
data source, before the knowledge base could even be deleted. Either way it has to run in
the background.

## Product test (2026-12-26)

`backend/spikes/t12_product.py run`: the knowledge connector through Cordin itself.

| Step | Result |
|---|---|
| Owner creates the connector | `ready` in 14 s |
| Upload a Markdown and a PDF file | both `INDEXED` after 105 s |
| Publish an agent with `Retrieve` | `live` in 263 s |
| Two questions, one per file | answered with each file's codeword; one search each |
| Drift | no findings |
| Delete the Markdown file, ask again | only the PDF was found |
| Kill switch on `Retrieve` | the agent made no tool call |
| Delete the agent and the connector | no harness, target or knowledge base left after 237 s |

**F91. A published agent searches through the gateway connector.** `allowedTools`, Cedar,
the kill switch and drift work for it as for other connectors.

**F92. Results reach the model without AWS identifiers.** Each was
`{"results":[{"document","text","score"}]}`, with `page` for the PDF. No reply or result
held the account ID, an ARN or the knowledge base ID.

**F93. With its only tool blocked, Nova 2 Lite may answer oddly.** It was told to answer
from the documents, had no tool, and replied with an unrelated refusal about security
planning. No tool was called.

## Not tested here

- Image extraction (it was turned off) and large PDF or DOCX files.
- Retrieval quality on real documents.
- Whether storage has a minimum charge: check Cost Explorer.
- A failed search's replacement message, live. Offline tests cover it.
