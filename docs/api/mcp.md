# MCP and connection help

Run `glm serve` and a separate `glm worker`. Apply migrations through `102_read_audit_ctx.sql`
with the existing database migration command before serving this version.

The official MCP Python SDK implements both transports:

- Streamable HTTP: `/mcp/{notebook}` or `/mcp`. Send the REST bearer token on every
  request. The latter exposes `list_notebooks` and (when at least one verified grant has
  `read` scope) `search_notebooks` and `ask_notebooks`, and requires `notebook` in each other tool's
  arguments. A shared agent credential sees only notebooks where its verified grant
  includes `read` or `write`.
- Local stdio: `glm mcp [--notebook SLUG] [--read-only]`. Reads the local registry
  directly. Stdout contains protocol messages only; logs go to stderr.

HTTP is stateless: no transport sessions, sticky routing, event store or resume
cache. The `Mcp-Session-Id` returned on initialization carries **only the
self-reported client name**, encoded for the header. It grants no authority;
credentials are checked on every request. Any process can interpret it after a
restart. Clients that omit it have `client_name="unknown"` in audits. The name
is untrusted client metadata, not proof of client identity.

SDK progress notifications are sent on the originating POST/SSE stream. `ask`
sends one when its stage changes and at most one every `GLM_MCP_PROGRESS_INTERVAL`
seconds (5) within a stage, with a short message a person can read — "Planning the
search", "Searching the notebook", "Writing — 12 s", or in Traditional Chinese for a
Chinese question "正在規劃搜尋", "正在搜尋筆記本", "正在撰寫 — 12 秒". The stages are
the answer service's `progress` events (`docs/api/answers.md`). Closing the stream
cancels generation and releases its semaphore. Stdio also supports
`notifications/cancelled`. A cancellation notification sent on a separate HTTP
request cannot target an in-memory request on another load-balanced process;
HTTP clients should close the active POST response to cancel. No output is
resumable after disconnect.

## Protocol versions

Pin `MCP-Protocol-Version: 2025-11-25`. Both HTTP endpoints support the SDK versions
through 2025-11-25. The 2026-07-28 stateless core, `server/discover` and `resultType`
are still unsupported. A POST such as `tools/list` with that version header gets
HTTP 400 and JSON-RPC error `-32600` with this message.

```text
Bad Request: Unsupported protocol version: 2026-07-28. Supported versions: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25
```

The read audit accepts a valid W3C `params._meta.traceparent`, using the HTTP
`traceparent` header only when that key is absent. Invalid values become null.
Unknown metadata keys are ignored and never echoed.

用戶端請固定使用 `MCP-Protocol-Version: 2025-11-25`。兩個 HTTP 端點均支援上列版本，
最高為 2025-11-25。尚未支援 2026-07-28 的無狀態核心、`server/discover` 與
`resultType`。以該版本標頭傳送 `tools/list` 等 POST 請求會收到 HTTP 400、
JSON-RPC 錯誤 `-32600` 及上列訊息。
讀取稽核只記錄有效的 W3C `params._meta.traceparent`，缺少該鍵時才採用 HTTP
`traceparent` 標頭。無效值記為空值，其他未知鍵一律忽略且不回傳。

## Notebooks that are not ready

When authentication is on, MCP checks the credential first: without a working token nothing
is said about a notebook. On `POST /v1/chat/completions`, after the publisher gate, a single
Bearer header leads to body validation before credential verification
([OpenAI-compatible chat](openai-compat.md)). In that mode, missing or malformed credentials cause no
database work. A well-formed notebook token requires an Oracle token lookup. Readiness
and cloud probes run only after verification and scope checks. An unverifiable token
receives 401 even when the named database is offline or unknown. The global endpoint
checks up to four notebooks at a time. Each check has `GLM_MCP_PROBE_SECONDS` (3)
within a shared 30-second deadline for the request.
A notebook that times out after authorization (owner or a scoped token) is
reported unreachable and its readiness probe is skipped for `GLM_MCP_UNREACHABLE_SECONDS` (15),
while bearer token verification always runs on every request before consulting that cache so
revocation takes effect immediately. This temporary memory expires on the next check, is scoped
to the registry instance and connection configuration, and is discarded when that
configuration changes. Token usage (`last_used_at`) is recorded only for grants the MCP
operation actually uses (`list_notebooks`, selected readable grants in `search_notebooks`,
or the target notebook of a tool call, resource read, or prompt call after scope checks;
`initialize`, `tools/list`, `resources/templates/list`, and `prompts/list` do not record
usage). Successful probes and token lookups use the notebook's bounded
session pool. `list_notebooks` lists ready notebooks with their scopes and
any notebook the caller may see that is not ready, with `state` and a `reason` saying
what to do:

| `state` | `reason` (example for slug `local`) |
| --- | --- |
| `needs_migration` | Notebook `local` needs a database migration: run `glm db migrate local`. |
| `uninitialized` | Notebook `local` is not initialised: run `glm db init local --title "<title>"`. |
| `stopped` | Notebook `local` is a cloud database that is stopped: start it with `glm cloud start local` (see docs/CLOUD.md). |
| `unreachable` | Notebook `local`'s database is not reachable right now; retry later, and check it with `glm db check local` if this persists. |
| `configuration_unavailable` | Notebook configuration is unavailable / 筆記本設定無法使用. |

The owner sees every notebook (and, for `unreachable`, what the connection attempt
saw). A token with `read` or `write` sees the notebook's state even if readiness fails.
If another database cannot verify the token because it does not answer, the listing
reports only an anonymous count (`unchecked` and numeric `unchecked_count` in
`structuredContent`). `/mcp/{notebook}` requires
a verified token with `read` or `write` scope. A verified token with neither answers `403`
`insufficient_scope` before a readiness probe. For an authorized token, a notebook that is
not ready answers `503` with `{"error":"notebook_<state>","detail":reason}`
and `Retry-After` for transient states (`unreachable`: 30 s, a starting cloud
database: 60 s). A caller whose token cannot be verified because the database is down
gets 401, just as for an invalid token or an unknown notebook.
The same `401` applies when verification fails because credentials are missing from
the configuration or Oracle has no sessions available. Once the owner or a scoped
token is authenticated, the named route reports `503 notebook_configuration_unavailable`
without a retry hint, or `503 database_unreachable` with `Retry-After: 30` for a session
limit. A closed restore fence reports `notebook_needs_migration`.

For a notebook that needs migration, MCP and OpenAI-compatible chat use `notebook_*`
availability codes (`503 notebook_needs_migration`, with advice to run `glm db migrate SLUG`),
while the browser API under `/api/v1` uses `database_*` state codes for the owner
(`409 database_needs_migration`). Other application and model errors shared by these
interfaces carry the same public code and message.

筆記本需要遷移時，MCP 與 OpenAI 相容聊天介面使用 `notebook_*` 可用性代碼，回傳
`503 notebook_needs_migration` 並提示執行 `glm db migrate SLUG`。瀏覽器的 `/api/v1`
則以 `database_*` 狀態代碼向擁有者回報 `409 database_needs_migration`。
各介面共用的其他應用程式與模型錯誤，公開代碼和訊息相同。

On `POST /mcp`, a token with no verified grant gets `401`. If grants verify but none
has `read` or `write`, the response is `403 insufficient_scope` before any readiness
probe. The server skips each grant lacking both scopes, even on a shared token.
It neither probes nor caches that notebook's readiness, leaves it out of the listing
and its counts, and leaves `last_used_at` unchanged. If a notebook the caller can
access hits the session limit and no accessible notebook is ready, the response
is `503 database_unreachable` with `Retry-After: 30`.
Variable names and file paths stay in local logs.

即使因設定缺漏或連線已滿而無法驗證，仍回傳 `401`。通過驗證與權限檢查後，指定
筆記本的設定無法使用時會回傳 `503 notebook_configuration_unavailable`，不附重試提示。
連線已滿時則回傳 `503 database_unreachable` 與 `Retry-After: 30`。
變數名稱與檔案路徑只寫入本機日誌。

全域端點 `POST /mcp` 若無任何授權通過驗證，會回傳 `401`。若有授權通過驗證，
但都沒有 `read` 或 `write` 權限，會在檢查筆記本狀態前回傳 `403 insufficient_scope`。
即使使用共享權杖，兩種權限皆無的筆記本也不會列出或計入總數，伺服器不會探測或快取
其狀態，也不會更新 `last_used_at`。清單只會匿名統計其他無法完成驗證的筆記本。
若有權限的筆記本（擁有者則為任一本）連線已滿，且沒有可用的筆記本，會回傳
`503 database_unreachable` 與 `Retry-After: 30`。

具名端點 `/mcp/{notebook}` 要求已驗證的權杖具有 `read` 或 `write` 權限。兩者皆無的
權杖會在檢查筆記本狀態之前收到 `403 insufficient_scope`；權限足夠但筆記本尚未就緒時
會收到 `503`。無法驗證的權杖則收到 `401`。

## Tools

Each tool has descriptions and an input/output JSON schema. The **text content** of a
result is written for the calling model: for `search`, numbered passages, each with
the source title, where it is (heading path, page), whether it is derived, the stable
handle `source_id=… version=… start=… end=…` and the passage text — no JSON syntax,
duplicated fields, passage ids or scores. **`structuredContent`** keeps the complete
machine-readable result (ids, ordinals, token estimates, scores, timings).
Operational/validation failures return `isError: true` with the text
`Error (code): detail`, including attempts to call tools absent from the
scope-filtered list. `structuredContent` contains `error` and `detail`. Application and
model failures use the HTTP API's public code and message, including `upload_too_large`,
`context_too_large` and `model_rate_limited`. An unexpected internal error becomes
`operation_failed` with the generic HTTP message. A malformed protocol message remains
a protocol error.

工具失敗時，`structuredContent` 的 `error` 和 `detail` 會列出錯誤代碼與說明。應用程式與模型錯誤沿用 HTTP API 的公開代碼和訊息。未預期的內部錯誤會以 `operation_failed` 搭配通用訊息回報。

| Tool | Scope | Arguments and result |
| --- | --- | --- |
| `search` | read | `query`, `k=10` (1–100), `source_ids`, `kinds`, `include_derived=false`, `include_curated=true`, `expand=false`; ranked exact passages with source, version, title, text, heading/page, Unicode range, provenance, `approved` (`[CURATED: approved note, model-written, not independent evidence]` in text output for approved derived notes); structured: also `content_sha256` on each hit, ids, score, `queries` (every query actually searched) and `planning` |
| `ask_notebooks` (global `/mcp` only) | read | [Stateless cited research](research.md), including notebook identity and coverage. |
| `search_notebooks` (global `/mcp` only) | read | `query`, optional `notebooks` (≤64 unique slugs; omit for default scope), `k=10` (1–100), `mode="hybrid"` (`hybrid`\|`vector`\|`text`), `include_derived=false`, `include_curated=true`; federated equal-rank RRF search (`1/(60 + local_rank)`, not calibrated across notebooks; equal-rank ties ordered by `-hit.score` before `notebook` slug) sharing the request's 30 s deadline and returning `{query, mode, fusion, items: [{notebook, rank, local_rank, fusion_score, hit, citation_uri}], next_cursor: null, notebooks: [{notebook, status, hits\|code}], unchecked, partial}`. Each `citation_uri` is `glm://{notebook}/passages/{source_id}/{version}/{start}-{end}` and resolves via `resources/read` or `read_passage`. |
| `read_passage` | read | `source_id`, `version`, `start`, `end` (code points) — or a `chunk_id` — and `neighbors=0` (0–5), returning `content_sha256` at the top level and on each passage; a range read returns `provenance` and `approved` at the top level along with the exact range text and containing passages; a `chunk_id` read returns them on each passage. `approved` is `true` only when the version read equals both `approved_version` and `current_version`, rendered as `[CURATED: approved note, model-written, not independent evidence]` in text output; older versions are never approved. |
| `read_source` | read | `source_id`, `offset=0`, `limit=8000` (1–50000), optional `version`; `text`, `content_sha256`, `provenance`, `approved` (`true` only when the version read equals both `approved_version` and `current_version`, rendered with `[CURATED: ...]` in text output), `char_start/end`, `total_chars`, `next_offset` |
| `ask` | read | `question`, optional `thread_id`, `model` profile, `context_mode=auto`; answer, citations (each with `provenance` and `approved`), `evidence`, `support` (`"original"`, `"curated"`, or `"derived"` when citations are present), `gap`, derived provenance |
| `list_sources` | read | optional title `query`, `kind`, `status`, `cursor`, `limit=50`; items and next_cursor |
| `get_source` | read | Exactly one of `source_id` or `doc_key` (optionally qualified by `producer`). Metadata, statistics, active ingestion job, publisher attribution and evidence version history. |
| `source_status` | read | `source_id`; metadata, statistics and active ingestion job |
| `add_source` | write | exactly one of `url`, `text` (requires title), or stdio `file_path`; queues ingestion and returns source ID, status and job |
| `add_note` | write | `title`, `body`; a derived Markdown source through ingestion |
| `notebook_info` | read | title, description, source counts, allocated storage, model profiles and update timestamps |

**Inspect a source.** `get_source` resolves a case-sensitive `doc_key` to a live
source in the selected notebook. When multiple producers have the same visible
key it returns `ambiguous_doc_key` with the detail
`doc_key matches documents of more than one producer; pass producer`.
The result includes `publisher` (`producer`, `doc_key`, `control` or null for an
ordinary source), `current_version` (null before first ingestion), `versions`
and `versions_truncated`. The newest 20 evidence versions appear first, one
per line in text. Each entry has `version`, `created_at`, `content_sha256`, `chars`
(Unicode code points), `current` and `approved`. Only an approved current
version has `approved: true`. Publisher revisions can advance without creating
a new evidence version.

`get_source` 請擇一提供 `source_id` 或區分大小寫的 `doc_key`。多個發布者使用相同
有效鍵時會回傳 `ambiguous_doc_key`，請加上 `producer`。結果含發布者資訊、
目前版本及由新到舊最多 20 筆證據版本，每筆列出建立時間、雜湊、碼點數、
是否為目前版本及核准狀態。只有目前版本可能已核准。`versions_truncated`
為真表示還有更早版本。發布修訂號可能與證據版本不同。

For stored answers, citation `approved` and `support` reflect current source approval and
availability; the saved answer text and citation snapshots remain as originally written.

For `search`, `read_source`, `read_passage` and `get_source`, `content_sha256`
covers the entire extracted text of the indicated evidence version encoded as UTF-8,
even for a single page or passage. It matches [publisher status](publish.md) for
that evidence version.

`content_sha256` 是該證據版本完整擷取文字的 UTF-8 雜湊，即使只讀一頁或一段，
也可與同一證據版本的發布回執核對。

**Stable handles.** A passage id changes when a source is reprocessed (passages are
rebuilt in place; source, version and ranges stay). Anything a client keeps — a
citation, a bookmark, a link — should be **source + version + code-point range**:
that is what search results, citations and `read_passage` use. `chunk_id` is still
accepted and returned in structured content, for use within one conversation only.
`read_passage` range reads are limited to 50,000 code points and reject a range outside
the stored version. For longer text use `read_source` and follow `next_offset`.

`search` with `expand: true` runs the planning step of the HTTP search API: one quick
model call on the server (about a second) that also searches in the notebook's other
language (Traditional Chinese or English). It helps when the question and the sources
may be in different languages; a capable client can instead issue the second query
itself. The text names the queries actually searched; structured `queries` and
`planning` (`status`: `expanded`, `skipped` or `fallback`) say what happened.

An unsaved `ask` requires only read. Continuing an existing thread additionally
requires write; this is checked even if a client bypasses tool discovery. `ask` and
OpenAI-compatible completions are answered by the same answer service as the web
application (`Answers.prepare_exchange` / `Answers.events`, see "Extending the answer
path" in `docs/api/answers.md`): an unstored exchange writes nothing to `messages`;
a stored one is closed as `cancelled` when the client goes away, at any stage. The
external layer (`glm/mcp/answer.py`) only adds the thread bookkeeping (lock, imported
client history, `mcp.answer` audit entry, derived label) through the service's hooks.
All client history is context, never evidence. No connection is held during a model
call.

`[n]` refers to citation marker `n`, which has source, version, quote, and exact
Unicode code-point range. `[start,end)` means Python `text[start:end]`, including
emoji and non-BMP Han characters. `read_source` reads only the requested range from
the database: the stored CLOB counts UTF-16 code units, so one statement walks it
inside the database to convert the code-point range and returns just that page (a
180 000-character source is never loaded to return 8 000 characters). Follow
`next_offset`, pinning the returned `version`, until null; long content is never
silently truncated.

URL/file originals default to original provenance. Pasted text defaults to
**derived**, and all `add_note` content is derived. `add_source.provenance` may be
`original` only for unmodified human/source material. Never label model-authored
text original. MCP `search` and `search_notebooks` include approved derived notes by
default (`include_curated=true`) and exclude other derived material unless
`include_derived=true`; read operations always expose provenance and whether the
returned version is approved.

Every MCP write appends `mcp.add_source`, `mcp.add_note` or `mcp.answer` audit
entries containing `token_name` and `client_name`. No new token scopes or jobs
are introduced. Sources use the existing `source.ingest` contract.

Unknown, deleted, withdrawn and retracted sources all return `not_found` with
`Resource not found / 找不到資源`. The same applies to an inaccessible or unknown
`notebook` argument at the global endpoint. Tool failures carry this pair in
`structuredContent`. Resources and prompts use JSON-RPC error `-32002` with
the same pair in `error.data`. The `summarise_source` prompt checks source
visibility before returning a prompt. Authentication and scope checks still
precede reading.

找不到、已刪除或已撤回的來源，以及全域端點上不存在或未獲授權的筆記本參數，
皆回傳相同的 `not_found`。工具在 `structuredContent` 回報，資源與提示則在
JSON-RPC 錯誤的 `error.data` 回報。驗證身分及權限的順序不變。

## Local notebook readiness

Local stdio sessions recheck the selected notebook before a direct tool call,
resource read or prompt. A notebook waiting for migration returns
`notebook_needs_migration` and receives no read audit for that request.
Resource lists skip unavailable notebooks. After migration, retry in the
same session.

本機 stdio 連線每次直接呼叫工具、讀取資源或取得提示詞前，都會重新確認指定的
筆記本是否就緒。待遷移的筆記本會回傳 `notebook_needs_migration`，這次要求不會
新增讀取稽核紀錄。資源清單會略過未就緒的筆記本。遷移完成後可在同一條連線重試。

## Read audit

After scope checks, MCP records one read per participating notebook in `read_audit`.
This includes saved and unsaved questions, resource listings and reads, prompts,
and each ready notebook listed or actually searched at the global endpoint.
Discovery (`initialize`, tool, template and prompt lists) creates no record.
The log contains the owner or local grant identity, surface, operation, time,
unverified client name, protocol version, outcome and up to 50 distinct returned
source IDs with the full distinct count. It omits queries, arguments and text.
If recording fails, the call fails with `operation_failed` and returns no data.

**Known limitation for saved answers.** An `ask` with a thread ID commits the
answer before writing its read audit. If the audit insert fails, the caller
receives `operation_failed`, but authorized readers can still retrieve the
answer from the thread over REST. REST reads are unaudited by design.

The [project preview](ctx.md) uses the same audit log and retention period.
Its surface and operation are both `ctx`. An audit failure returns HTTP 503.

Owners can run `glm audit reads SLUG [--since ISO8601] [--token NAME] [--limit N] [--json]`
locally. Results are newest first (default 50). Times without an offset use UTC.
Each insert removes at most 100 expired records in the same transaction, so a
quiet notebook can retain records longer than the configured period.

通過權限檢查後，MCP 會在每本實際讀取的筆記本中記錄一次操作，包含結果、
身分、未驗證的用戶端名稱、相異來源總數及最多 50 個來源 ID。查詢、參數、
段落和回答內容不會寫入。寫入失敗會回傳 `operation_failed`，不提供資料。

**儲存回答的已知限制。** 指定對話串 ID 的 `ask` 會先儲存回答，再寫入讀取稽核紀錄。
若稽核寫入失敗，呼叫端會收到 `operation_failed`，有權限的讀者仍可透過 REST
讀取該對話串中的回答。依設計，REST 讀取不會寫入稽核紀錄。

[專案脈絡預覽](ctx.md) 共用同一份稽核紀錄與保留期限，介面與操作皆記為 `ctx`。
稽核寫入失敗時回傳 HTTP 503。
擁有者可在本機執行 `glm audit reads SLUG`。每次寫入最多清除 100 筆過期紀錄。

## Resources and prompts

`resources/list` pages over ready sources visible to the token. Its opaque cursor
also traverses notebooks at `/mcp`. A resource is
`glm://SLUG/sources/ID`, represented as JSON containing extracted text, version,
provenance and ranges. Follow `next_uri` for the next text page.

Templates:

- `glm://{notebook}/passages/{source_id}/{version}/{start}-{end}` (stable)
- `glm://{notebook}/passages/{chunk_id}` (an id from an earlier result; not stable)
- `glm://{notebook}/sources/{source_id}{?offset,limit,version}`

Prompts: `answer(question)`, `summarise_source(source_id)`, `weekly_changes()`.
At `/mcp` each prompt also requires `notebook`.

## Local file imports

Set `GLM_MCP_FILE_ROOT` to an explicit directory to enable stdio `file_path`.
Paths must be relative regular files beneath that root. Directory traversal,
absolute paths, symlinks (including intermediate components), FIFOs and devices
are rejected. Descriptor-relative opens avoid symlink race escapes. The normal
upload size limit applies. HTTP never exposes or accepts `file_path`.

## Connection help

`GET /api/v1/notebooks/{nb}/connect` uses the usual read authentication, including
browser sessions. Returns `notebook`, `mcp_url`, `openai_url`, and six `recipes`
with `client`, bilingual `title`/`instructions` and `config`. Clients are
`claude-code`, `claude-desktop`, `cursor`, `codex`, `joplin`, `curl`.

Responses use `Cache-Control: no-store`. Tokens are placeholders by default.
Optionally supply `X-GLM-Connect-Token` with a read token created in this notebook
within the last five minutes; only that explicitly supplied token is embedded.
Owner tokens and stored credentials are never projected.

`glm connect SLUG [--client NAME] [--language en|zh-Hant]` prints the same recipes.
Notebook Settings → Connect displays them with a copy action. The GUI keeps
placeholders; create a token in the existing section above and substitute it.

Citation links in completions use the web application's one passage address,
`/n/{nb}/passage?source=ID&version=N&start=N&end=N` (code points), built with
`glm.notes.links.passage_url`. `GET /api/v1/notebooks/{nb}/connect/passages/{chunk_id}`
still resolves an older `chunk_id` link while that passage exists.

Settings (feature-owned `MCPSettings`, same `GLM_` prefix):

| Variable | Default | Meaning |
| --- | --- | --- |
| `GLM_PUBLIC_URL` | request origin / CLI loopback and GLM_PORT | External base URL, including any deployment path prefix; used for snippets, citation links and MCP allowed host/origin |
| `GLM_READ_AUDIT_DAYS` | 30 | Read history retention in days (1–365) |
| `GLM_MCP_FILE_ROOT` | unset | Explicit stdio import directory |
| `GLM_MCP_PAGE_SIZE` | 50 | Resource-list page size, 1–200 |
| `GLM_MCP_MAX_BODY_BYTES` | 2000000 | HTTP body limit for MCP and completions |
| `GLM_MCP_PROGRESS_INTERVAL` | 5 | Seconds between `ask` progress notifications within one stage |
| `GLM_MCP_PROBE_SECONDS` | 3 | Limit for checking one notebook (readiness and token) at the global endpoints |
| `GLM_MCP_UNREACHABLE_SECONDS` | 15 | How long a notebook that did not answer is reported unreachable without a new probe |

Loopback MCP hosts are allowed. Remote deployment requires `GLM_PUBLIC_URL` so
host and origin validation can permit the intended domain. Configure reverse
proxies to preserve that host. CORS is not enabled; these are bearer-authenticated
native clients, not cross-origin browser APIs.
