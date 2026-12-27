# Write scope audit — separate follow-up

Inspected baseline: 9e30b27. Publisher implementation does not change these permissions.


A response containing existing notebook content or metadata that the caller did not send requires read AND write, checked before mutation/generation.
This includes success, conflict/error, duplicate and SSE branches. IDs/acknowledgements of the operation alone may remain write-only. Apply a new ReadWriteActor/scopes-all helper to every “add read” row; preserve response contracts. Do not redefine write as implicitly including read.
Every WriteActor route is below; paths are relative to /api/v1/notebooks/{nb}; {id} denotes that route's typed resource ID.

| Route(s) | Existing response contains unsent notebook data? | Proposed authorization |
|---|---|---|
| PATCH (notebook root) | Yes: full notebook, merged settings/description | add read |
| POST /threads | No: new empty thread, supplied/default title | keep write |
| PATCH /threads/{id} | Yes: message_count and last_message_preview | add read |
| DELETE /threads/{id} | No content: 204; busy/existence signal | keep write |
| POST /threads/{id}/messages | Yes: answer/citations, JSON or SSE | add read |
| POST /ask | Yes: answer/citations | add read |
| POST /messages/{id}/note | No: source_id/job_id only | keep write |
| POST /sources | Yes: duplicate source detail | add read |
| POST /sources/upload | Yes: duplicate source detail | add read |
| POST /sources/reprocess | Yes: Job payload includes notebook snapshot count/upper_id | add read |
| PATCH /sources/{id} | Yes: complete source detail | add read |
| PUT /sources/{id}/text | Yes: source detail; conflict exposes existing version/revision metadata | add read |
| DELETE /sources/{id} (including purge) | No: 204 | keep write |
| POST /sources/{id}/refresh | Yes: full/deduped Job; retained hash and existing progress possible | add read |
| POST /sources/{id}/reprocess | Yes: Job includes retained original hash; deduped progress | add read |
| POST /notes | Yes: creation_key is global; existing snapshot/text on retry | add read |
| POST /notes/ask | Yes: generated Markdown with citations | add read |
| POST /notes/attachments | No: fresh ID/URL, supplied filename and detected MIME | keep write |
| PATCH /notes/{id}/pin | No: supplied pinned value only | keep write |
| POST /pages/render | Conditional: message_id hydrates stored citation aliases into HTML | add read for entire route |
| POST /messages/{id}/page-feedback | No content: ID, supplied key/kind; block existence signal | keep write |
| POST /pages/answers | Yes: answer/page/citations, including SSE | add read |
| POST /watches | No: new watch/config and operational defaults | keep write |
| PUT /watches/{id} | Yes: existing watch state/history/error fields survive replacement | add read |
| DELETE /watches/{id} | No: 204 | keep write |
| POST /watches/{id}/run | Yes: global learn.run dedupe can return someone else's Job | add read |
| POST /inbox/{id}/accept | Yes: complete candidate row/title/URL/summary | add read |
| POST /inbox/{id}/reject | Yes: complete candidate row | add read |
| PATCH /gaps/{id} | Yes: complete knowledge-gap row/question | add read |
| PUT /learn/settings | No: returns submitted Policy with defaults | keep write |
| POST /learn/run | Yes: shared deduped Job payload/progress/error | add read |
| POST /joplin/reproject | No: queued=true | keep write |
| PUT /joplin/exclusions | No: supplied folder IDs | keep write |
| POST /joplin/import | No: fresh job_id, including dry-run | keep write |
| POST /artifacts/templates | No: fresh ID and submitted template | keep write |
| DELETE /artifacts/templates/{id} | No: 204 | keep write |
| PATCH /artifacts/schedules/{id} | Yes: enriched existing schedule/configuration | add read |
| DELETE /artifacts/schedules/{id} | No: 204 | keep write |
| POST /artifacts | Yes: stored template instruction and notebook language can be returned | add read |
| POST /artifacts/{id}/cancel | Yes: complete artifact, including generated content/steps | add read |
| POST /artifacts/{id}/resume | Yes: existing artifact content/checkpoints | add read |
| POST /artifacts/{id}/regenerate | Yes: inherited title/parameters/instructions | add read |
| DELETE /artifacts/{id} | No: 204 | keep write |
| POST /artifacts/{id}/note | No prose: source_id/job_id or duplicate source_id only | keep write |
| POST /artifacts/{id}/schedule | Yes: schedule payload copies artifact title/parameters | add read |
| POST /v1/chat/completions (absolute path) | Yes; persistent conversation conditionally requires write | already read+write when storing; no change |

MCP writing tools:

| Tool | Response and current scopes | Proposal |
|---|---|---|
| add_source (including stdio file variant) | write; embeds complete ingest.create result, including duplicate source | require read+write for listing and calling |
| add_note | write; same cross-source dedupe/detail exposure | require read+write for listing and calling |
| ask with thread_id | read at dispatch + write in answer.prepare; answer/citations | keep both; guard prepare itself for direct callers |
| ask without thread_id | read; unsaved exchange, no saved conversation | unchanged; not a document-write tool |

No other MCP tool writes notebook content; token-use accounting is incidental to authentication. Clients: the web token form always includes read, so its normal sessions retain behavior; arbitrary API-created write-only sessions lose listed content-bearing operations.
Joplin DAV uses joplin scope (a bidirectional sync permission), not write; its gateway is unchanged. Its OpenAI-compatible AI client already needs read and write for saved conversations.
Channels use owner-managed reader/writer bindings, not access-token scopes; their roles remain unchanged. Direct channel/Joplin service calls are not HTTP dependency checks.
MCP read+write tokens and LOCAL retain behavior; MCP write-only clients must use ingest HTTP for publishing or receive read authority intentionally.
Docs must stop implying write is confidentiality-safe. jobs/tokens/joplin scopes can expose data or grant read authority; auditing those broader capabilities is separate from this requested write audit.

