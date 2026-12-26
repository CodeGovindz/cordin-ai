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

## Not tested here

- Image extraction (it was turned off) and large PDF or DOCX files.
- Retrieval quality on real documents.
- Whether storage has a minimum charge: check Cost Explorer.
- The connector inside a Cordin harness, and its results through the tool filter.
