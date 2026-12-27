# ADR 0001 — Owner research history in a chosen notebook

Accepted 2026-12-24. Implements the owner's Phase B decision 1A.

## Context

The November federation design proposed a single configured home notebook. The
owner subsequently chose a storage notebook per conversation. A notebook can
have read and write grants held by people who have no access to the other
notebooks included in an answer. Even a conversation title or a model's prose
can reveal material from another notebook.

## Decision

A request to `/ask` may be stateless. Saving a conversation requires the
owner to choose a storage notebook. The selection to search is independent.
Migration 022 installs `research_threads` and `research_messages` in every
notebook. These tables use only a local cascading foreign key. An answer's
native JSON contains its selection, queries, coverage and verified citations.
Its CLOB holds the text. A citation stores an inert locator (notebook slug and
identity, source and chunk identifiers, version and Unicode code-point interval)
and a copy of the exact words, title, page, heading, provenance and approval at
answer time. Two databases never participate in one SQL statement or transaction.

All stored operations require owner authority, including listing, downloading
and deletion. The signed owner browser session uses the usual CSRF checks.
A read or write token for the storage notebook cannot read this history through
ordinary chat, a message ID, a note conversion, or a global MCP tool. Ordinary
chat tables remain separate. No research messages enter ingestion, indexing,
retrieval, feeds or Studio. A follow-up supplies bounded conversation text for
context and retrieves new passages. Only those fresh passages can support the
answer. Approval of a derived note never makes it original evidence.

The storage notebook alone suffices to reopen, export and restore the history.
Checking a passage uses the source notebook's own authenticated content route.
The browser supplies the saved notebook identity and compares the version,
source and exact text. A missing or changed source leaves the historical quote
visible without claiming that it still matches the live notebook.

## Consequences

Deleting or purging an original, revoking a grant, or withdrawing approval
does **not** erase or rewrite copies in owner history. To remove them, delete
the corresponding answers or conversations in each storage notebook. Delete
the whole conversation if later turns also contain sensitive text. Earlier
exports and backups remain independent copies. Treat the storage notebook and
its archives as containing material from every notebook the owner searched.

The API commits a leased assistant placeholder before planning. The thread
lock and unique streaming index serialize writers across processes. Completion
checks that the lease is still live. Cancellation closes the placeholder, and
expired writers become failed at recovery or the next access. Restore closes
even an unexpired placeholder. No transaction spans generation. Count-only
answer audit details exclude titles, search terms, notebook names and source IDs.

A mandatory home would hide old conversations when the setting changed. A
shared external history database would break notebook portability. Replication
to every searched notebook would multiply deletion obligations. Reusing
ordinary message rows would require every chat consumer and exporter to police
a new authority boundary. The separate owner tables retain the existing answer
engine, model limits, verifier and chat pagination without those dependencies.
