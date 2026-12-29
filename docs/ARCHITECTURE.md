# Architecture

`google-lm` is a self-hosted research workspace where **one notebook = one Oracle AI Database schema** and **Oracle AI Database (26ai) is the only persistence layer**.

## Principles

1. **Everything lives in the notebook database.** Raw files (`BLOB`), extracted text (`CLOB`), chunks, 384-dimensional embeddings (`VECTOR(384, FLOAT32)`), Oracle Text index (`WORLD_LEXER`), chat history, artifacts, interactive page feedback, Joplin items, channel bindings, job queue, schedules, bearer tokens, and audit log are all tables in the same schema. One ACID transaction covers metadata, text, and vectors.
2. **Self-contained notebooks.** No table references another database. Moving or backing up a notebook means exporting that schema with `glm archive` (`.glma`). The application's only out-of-database state is its configuration under `~/.config/google-lm/` (`databases.toml`, the bootstrap file that lists database connections and their secrets, including references to password files and wallets; `models.toml`, the model providers; `channels.toml`, the channel accounts; and `service.env`, the service environment)—which holds no content of any notebook—and the cached ONNX file under `~/.cache/google-lm/models/`. Because a channel account belongs to an installation and can serve chats across several notebooks, a moved or restored notebook needs the destination installation to have that channel account configured in `channels.toml` for its chat bindings to work (`glm doctor` lists any bindings whose account is not configured on this host).
3. **Always Free 26ai envelope.** Runs without `SYSDBA` at runtime and opens sessions on demand (`python-oracledb` thin mode with asyncio). API and worker processes default to at most four sessions per notebook; other processes default to two. The database limit is 30 across processes, and no transaction remains open across a model call or long job.
4. **Evidence provenance.** Source rows carry `provenance IN ('original', 'derived')`. Machine conversions of originals (PDF/Office text extraction, ASR transcripts, captions, vision OCR) stay `'original'` and record their method in `metadata.extraction`. Model-authored outputs (saved answers, summaries, digests, Studio artifacts) are `'derived'` and never counted as independent evidence: the evidence verdict (`Message.evidence`) counts only `'original'` citations and never counts `'derived'` content. Derived sources whose current version has been approved by the notebook owner (`POST /sources/{id}/approve`) or by an authorized producer (`publish_producers.can_attest = 1`, `approved: true`) are curated notes (`sources.approved_version = sources.current_version`). Single-notebook search (`POST /api/v1/notebooks/{slug}/search`) defaults to `include_derived=true`, so derived hits are returned and labelled with their `provenance` (callers can pass `include_derived=false` to return original passages only, and curated notes stay in only with `include_curated=true`); agent and federated search (`POST /api/v1/search`, MCP `search` and `search_notebooks`) include curated notes by default (`include_derived=false, include_curated=true`), and completed answers report a 3-way `support` classification (`original`, `curated`, `derived`) alongside `evidence`. Every citation resolves to `(source_id, version, char_start, char_end)` in Unicode code points.

## Schema (`server/migrations/001_core.sql` – `102_read_audit_ctx.sql`)

### Core tables (`001_core.sql`)

- `schema_migrations` — applied migration versions and SHA-256 checksums (created by the migration runner, `glm.db.migrations`, before the first migration).
- `notebook` — single-row table (`CHECK (singleton = 1)`) holding title, description, icon, and JSON settings.
- `embedding_sets` — registered embedding configurations (`provider`, `model`, `dims`, `distance`, `table_name`, `is_active`). Each set has its own vector table `chunk_vec_<set id>` (`VECTOR(dims, FLOAT32)`), created by `glm db init`; vector search is exact (`VECTOR_DISTANCE`) and no approximate vector index is created.
- `blobs` — content-addressed `BLOB` store keyed by SHA-256; a blob is deleted only when no row references it any more (the foreign keys refuse otherwise).
- `sources` & `source_versions` — source catalogue and immutable version history (`text_content CLOB`, `structure JSON`).
- `chunks` — passage slices (`char_start`, `char_end`, `heading_path`, `page_from`, `page_to`, `anchor JSON`) with Oracle Text index `chunks_text_idx` (`CTXSYS.CONTEXT`, `GLM_LEXER` = `WORLD_LEXER`, `SYNC (ON COMMIT)`).
- `threads`, `messages` & `message_citations` (`020_answers.sql`) — conversation turns and their citations, one row per citation.
- `artifacts` — generated outputs, constrained to `provenance = 'derived'` (`065_studio.sql`).
- `jobs` & `schedules` — database-backed work queue and cron scheduler.
- `access_tokens` & `audit_log` — SHA-256 hashed bearer tokens and append-only audit trail.

### Feature migrations (`010` – `102`)

- **Ingestion, retention, OCR & curation (`010`–`017`, `glm.ingest`)** — `source_ingest_requests` (request fencing, raw byte retention and deferred rebuilds via `reprocess_by` in `017_ingest_reprocess.sql`), `raw_content_sha256` & `raw_released_at` for rolling retention of superseded URL originals, daily `ingest.maintain` schedule, `source_ocr_pages` per-page vision OCR checkpoints, publisher namespaces/documents/receipts (`015_publish.sql`), and derived-source curation (`016_curation.sql`: `publish_producers.can_attest`, `sources.{approved_version,approved_at,approved_by,approved_via}`, and the `sources_approval_current` trigger that clears stale approvals whenever `current_version` advances).
- **Answers & retrieval (`020`, `glm.retrieve`, `glm.answer`)** — Hybrid RRF retrieval combining in-database `VECTOR_DISTANCE` and Oracle Text `CONTAINS`, query expansion, streaming SSE answers, and quote/offset citation verification. The [bilingual retrieval planning Preview](EVALUATION.md#preview-bilingual-retrieval-planning) and its first-turn translation option are off by default.
- **[Cross-notebook research](api/research.md) (`022`, `glm.research`)** — `POST /api/v1/ask` and global MCP `ask_notebooks` check read access per notebook and return stateless answers. Only the owner can save and access [research history](adr/0001-research-history.md). One selected notebook stores `research_threads`, `research_messages` and historical citation snapshots. No SQL statement or transaction spans databases. Follow-ups retrieve fresh passages.
- **Joplin gateway (`030`–`031`, `glm.joplin`)** — WebDAV sync target (`/dav/{nb}/`) storing Joplin items, locks, and resources in Oracle and projecting notes and attachments into `sources` through `source.ingest`.
- **MCP & OpenAI compatibility (`040`, `glm.mcp`, `glm.openai_compat`, `glm.connect`)** — Streamable HTTP (`/mcp/{nb}`) and stdio (`glm mcp`) MCP servers, client recipe generator (`glm connect`), and the OpenAI-compatible `/v1/models` and `/v1/chat/completions` (`/v1/responses` answers 404 so that clients such as Joplin fall back to chat completions).
- **Protocol authentication** — DAV, MCP and OpenAI-compatible HTTP routes return `401` when notebook token verification cannot finish, including missing configuration and exhausted sessions. Publisher credentials retain their explicit rejection. Named routes check scope before probing readiness (`403` for missing scope). On these routes a scoped token or authenticated MCP/OpenAI owner receives `503 database_unreachable` with `Retry-After: 30` on session exhaustion and `503 notebook_configuration_unavailable` without a retry hint on configuration failure. DAV requires a real `joplin` grant even when the Basic password matches the owner.
- **Global protocol listings** — `POST /mcp` accepts grants with `read` or `write`. `GET /v1/models` accepts grants with `read`. Each route filters verified grants before probing or caching readiness, listing notebooks, deciding session capacity or recording use. If no grant verifies, the token gets `401`. If grants verify but none qualifies, MCP returns `403 insufficient_scope` and the model list returns `200` with empty `data` and no `glm_notice`. With a qualifying grant, the listing counts other notebooks that could not finish verification anonymously. A session limit on a qualifying notebook (or any notebook for the owner) yields `503 database_unreachable` with `Retry-After: 30` only if no notebook is ready.
- **Messaging channels (`045`–`048`, `glm.channels`)** — Telegram, LINE, Discord and generic webhook pairing codes, chat bindings, inbound deduplication, and outbound delivery jobs (account credentials live in `~/.config/google-lm/channels.toml`). Partial outages may decline an unwritten message before its delivery is deferred; acknowledgement requires a committed receipt, a delivered reply, or a logged permanent delivery failure. Absent those outcomes, total outages, pending HTTP acceptance, transient reply failures and the 128-attempt limit leave deliveries unacknowledged (HTTP 503; polling retains its offset). A multi-event request succeeds only when every event has an outcome; deferred outcomes acknowledge one redelivery from a process-local cache of 128 entries for 300 seconds, after which eviction, expiry or restart allows fresh processing. Unconfirmed commits receive a pending notice, never a decline; their keys are retained for up to 300 seconds, capped at 128. Discord gateway events have no redelivery and decline only when acceptance is known not to have occurred. Outbound calls have a 40-second total deadline by default; Runtime.close() has 5 seconds, including adapter cleanup, and cancels unfinished work. Pending notices are skipped at 128 background tasks. Telegram polling preserves per-chat order and processes other chats after a deferral within a 100-update window. Its per-account done set retains finished updates until the offset passes them, with at most 100 completed entries outside the current window and DEBUG-logged eviction of the oldest; a full window waits for its unfinished head and reports `window_stalled:<update_id>`. Restart reuses existing receipts but can repeat receipt-free replies and notices (see the channel API contract). Fetched unfinished payloads dropped by Telegram are retried from process memory before later updates in their chat, without holding the Telegram offset; a WARNING records each transfer and its restart-loss risk. This memory is capped at 100 per account in addition to the current 100-update window, with `retained=N` in account state; overflow loses the oldest fetched update with a WARNING. Restart loses these already-dropped payloads. Command replay above the scan allowance sends a throttle notice without changing receipts, jobs or selection.
- **Self-updating learning loop (`050`–`053`, `glm.learn`)** — Source and topic watches, Inbox candidates (`accept`/`reject`), Knowledge Gaps from low-confidence or unanswered questions, source guides, digests, and notebook quality reports.
- **Interactive Pages (`060`, `glm.pages`)** — `page_feedback` and isolated Node 24 + Linux `seccomp` visual answer page rendering.
- **Studio (`065`–`067`, `glm.studio`)** — `artifacts`, `studio_steps`, `studio_templates` and `studio_feed` support [Studio outputs](STUDIO.md), including cited tables and two-host audio overviews. Table extraction uses the existing artifact workflow.
- **Notes editor (`070`, `glm.notes`)** — `note_attachments` (`BLOB`), idempotent note creation key index (`notes_create_key_idx`), citation reference tracking, and Milkdown (`@milkdown/crepe`, `@milkdown/kit`) + CodeMirror 6 editor integration.
- **Notebook archives (`090`–`092`, `100`, `glm.archive`)** — `archive_clock` (`ORA_ROWSCN` flashback snapshot clock), `archive_restore` (crash-safe restore state marker) and `archive_fence` (the write fence a restore closes in every process).
- **Operations & indexes (`093`–`095`)** — `ops_worker` heartbeat table, foreign-key indexes and `jobs_retention_idx` for [optional job cleanup](JOB_RETENTION.md). Migration 095 creates the index only. The operator enables the hourly schedule per notebook.
- **[Read audit](api/mcp.md#read-audit) (`101`–`102`)** — `read_audit` stores the caller, operation, outcome and returned source IDs for MCP and the optional [project context](api/ctx.md) endpoint. It omits queries and passage text.
- **Shared agent credentials & federated search (`glm.auth`, `glm.retrieve.federated`)** — One minted secret (`standard` 64-char URL-safe token or `publisher` `glmi_` + 64-char token) can be registered as an independent `access_tokens` row with the same ULID `id` and SHA-256 `token_hash` in up to 64 notebooks per call (`POST /api/v1/agent-tokens`, `PUT /api/v1/agent-tokens/{id}/grants/{nb}`, `glm agent-token`). No schema migration, central identity store, or cross-database reference is used: credential class is derived from the local row (`scopes == ["ingest"]` with a producer is `publisher`, anything else is `standard`), and scopes, expiry, revocation, producer namespaces, and audit rows stay strictly local to each notebook database (`token.grant` and `token.revoke` audit entries are written only when a notebook's grant state actually changes). A standard token checked against several notebooks runs at most one token `SELECT` for each notebook after the session's admission query, at most four at a time, 3 seconds for each by default and 30 seconds in all. A notebook not checked when the 30 seconds are over counts as not verified. There is no cache of credentials, so revocation takes effect on the next request; a bounded per-request usage map updates `last_used_at` only for grants the request actually used. Federated search (`POST /api/v1/search` and global MCP `search_notebooks`) shares one 30-second whole-request deadline across bearer verification and per-notebook retrieval (at most four notebooks at a time, 10 seconds for each; on timeout, disconnect or cancellation, cleanup cancels what is not finished and waits for a grace period, and a task that does not stop in that time may go on), intersects any requested `notebooks` filter with verified `read` grants, and merges results via equal-rank reciprocal rank fusion (`1 / (60 + local_rank)`, labelled as uncalibrated across notebooks, breaking equal-rank ties by `-hit.score` before `notebook` slug) with `glm://{notebook}/passages/{source_id}/{version}/{start}-{end}` Unicode code-point citations.

## Database lifecycle (`glm.db`)

- **Bootstrap (`glm db bootstrap`)**: connects once as an admin user (`SYSTEM` locally or `ADMIN` on Autonomous Database) to create the notebook schema user if it does not exist, grant it `DB_DEVELOPER_ROLE` and `CTXAPP`, and give it unlimited quota on its default tablespace.
- **Initialize (`glm db init`)**: applies pending SQL migrations and creates the notebook row if absent. If there is no embedding set, it loads `GLM_MULTILINGUAL_E5_SMALL` when using `oracle_onnx` and creates the first, active embedding set. Running it again is safe and leaves existing entries unchanged. Migration sessions allocate new tables' segments immediately; initialization and model installation use bulk call budgets, and embedding has its own inference budget (see `docs/DEVELOPMENT.md`).
- **Registry (`DatabaseRegistry`)**: loads `databases.toml` (auto-reloading when the file's mtime changes), opens pools lazily on first use, and caches readiness per notebook with a short TTL.

### Migration and restore locks

One auxiliary Oracle session locks the sentinel row in `schema_migration_steps` with
`FOR UPDATE NOWAIT` for the whole migration. A second migration gets `migration_running`
immediately, even across implicit DDL commits on the application session. The auxiliary
session sets a savepoint, then takes a shared lock on `archive_fence` and checks that the
notebook generation is still open. Serving transactions can share this lock. Restore
needs exclusive access and refuses to proceed if its wait expires.

For a statement whose text contains `archive_fence` in any letter case, the auxiliary
session rolls back to the savepoint, keeping the sentinel. The migration session takes
the fence lock and checks admission immediately before executing the statement and
again before recording the step. A change of generation or a closed fence aborts the
transaction, rolling back the DML. Recovery of a failed final migration takes the
exclusive lock and verifies the same restore mark and lease on each check. Oracle's
implicit commit releases the lock before DDL executes, so a restore can still race
with DDL. A failed second check stops the migration but cannot undo committed DDL.
After the step commits, the auxiliary session reacquires the fence and checks admission
before continuing. The DDL session sets
`DDL_LOCK_TIMEOUT` to 30 seconds and resets it to zero on exit. Before altering a table it also waits
up to 30 seconds for existing writers using a share lock, because online column additions
can wait beyond the Oracle DDL timeout. Retry checks the hashes of recorded steps and
skips those steps.

## Job queue & scheduler (`glm.jobs`)

- Enqueueing uses `dedupe_key` (`UNIQUE` index `jobs_dedupe_uk` over queued/running jobs) so duplicate requests coalesce idempotently.
- Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, renew `lease_until` heartbeats while a handler runs, and reclaim expired leases after a crash.
- Failed jobs retry with exponential backoff (`2 ** attempts` seconds, capped at one hour) up to `max_attempts`, then move to `state = 'failed'`.
- Handlers are auto-discovered from `glm/jobs/handlers/*.py` (`ingest`, `maintain`, `reembed`, `reprocess`, `learn`, `studio`, `channels`, `joplin`, `builtin`).

## Seam: creating sources

Any producer (HTTP upload, Joplin sync, channel message, self-update watch, notes editor) follows the same three steps inside one short transaction:

1. Store raw bytes via `blobs.put(conn, data, media_type)` (human-typed text is stored as a UTF-8 `text/markdown` blob first).
2. Create or update the `sources` row with `status = 'pending'`.
3. Enqueue `source.ingest` with payload `{"source_id", "raw_sha256" | null, "media_type" | null, "reason": "create|update|refresh|reprocess"}` and `dedupe_key = f"source.ingest:{source_id}:{raw_sha256 or 'fetch'}"`.

## Extension seams

- **API routers**: `server/src/glm/api/routers/*.py` exporting `router` (and optional `prefix`, defaulting to `/api/v1`).
- **Job handlers**: `server/src/glm/jobs/handlers/*.py` registering with `@job_handler("kind")`.
- **CLI command groups**: `server/src/glm/cli/commands/*.py` exporting `app: typer.Typer`.

## Studio (`glm.studio`, `web/src/features/studio`)

- **Ten artifact kinds, all `provenance = 'derived'`**: `briefing`, `study_guide`, `faq`, `timeline`, `mind_map`, `flashcards`, `quiz`, `comparison`, `custom`, and `audio_overview` (two-host podcast dialogue). `artifacts` enforces `CHECK (provenance = 'derived')`; saving an artifact as a notebook note writes a `kind = 'note'`, `provenance = 'derived'` source so generated content is never retrieved as original evidence.
- **Step-checkpointed background generation (`studio.generate`)**: the worker handler checkpoints each completed stage (evidence selection, model calls, speech segments, the final audio) in `studio_steps` (and stores audio blobs in `blobs`) in short transactions. No database session is held during LLM completion, TTS synthesis, or `ffmpeg` normalization, and interrupted or resumed jobs reuse completed steps.
- **Citation verification**: every claim in structured JSON artifacts and every dialogue turn in an `audio_overview` script is checked against the selected original passages (`provenance = 'original'`), resolving to exact `(source_id, version, char_start, char_end)` spans.
- **Audio overview synthesis and podcast feed**: TTS segments are normalized and concatenated with `ffmpeg` (`loudnorm`) into a 32 kbps mono 24 kHz MP3 (`audio/mpeg`) served with HTTP byte-range support (`206 Partial Content`) and an optional private Podcast RSS 2.0 feed (`/api/v1/notebooks/{nb}/artifacts/feed.xml`) authenticated by a revocable secret in `studio_feed` (`glm:archive=credential`).

## Answer Pages (`glm.pages`, `web/packages/page-renderer`, `web/src/features/pages`)

- **Ephemeral visual answers, not sources**: when an answer is better understood as a comparison, process flow, timeline, or trade-off analysis, `glm.pages` asks the model for a constrained Markdown-like page draft (`##` panels, 14 built-in components: `annot`, `api`, `ask`, `callout`, `chart`, `class`, `delta`, `er`, `flow`, `kv`, `sequence`, `state`, `timeline`, `tree`, untrusted Temml MathML, and `[[alias]]` citation tokens) over the verified citations and passages. The draft and alias map live in `messages.content` and `messages.metadata.page` on the existing assistant message (`060_pages.sql` adds only `page_feedback`); no `sources` row is created, so visual pages can never be retrieved as evidence.
- **Allow-list renderer + isolated Linux `seccomp` / Node 24 sandbox**: models never author executable HTML or scripts. `glm.pages.sandbox` applies a Linux `seccomp` (`libseccomp.so.2`) filter to deny socket/network syscalls and execs Node 24 (`--permission --allow-fs-read=<bundle> --jitless --disallow-code-generation-from-strings --max-old-space-size=96`) with `RLIMIT_CPU=5s`, `RLIMIT_AS=2 GiB`, and `RLIMIT_NOFILE=32`, and `web/packages/page-renderer/index.js` validates the rendered `<main>` against `ALLOWED_ELEMENTS`.
- **Opaque-origin iframe**: `GET /api/v1/notebooks/{nb}/messages/{id}/page` serves a self-contained HTML document rendered inside `<iframe sandbox="allow-scripts">` (without `allow-same-origin`) under a strict CSP that allows only the exact SHA-256 hash of the fixed `bridge.js` script and denies all network/resource loads. Clicking a citation or submitting block feedback (`useful` / `wrong` / `followup`) posts a structured message to the parent window, which validates the citation against the parent-held message metadata before opening the source reader or storing feedback.

## Cloud notebook lifecycle (`glm.cloud`, `web/src/features/notebooks`)

- **One OCI Autonomous AI Database per cloud notebook**: `glm cloud create <slug> --profile <oci-profile>` provisions an Always Free 26ai database (`is_free_tier=True`, 2 ECPUs, 20 GB storage, mTLS required, tagged `google-lm-slug=<slug>`), downloads its regional wallet to `~/.config/google-lm/wallets/<slug>/` (`0700`/`0600`), stores generated passwords in `~/.config/google-lm/secrets/<slug>/`, runs `lifecycle.bootstrap` as `ADMIN` and `lifecycle.initialize` as the application user, and registers the notebook in `databases.toml` using `password_file`, `wallet_dir`, and `wallet_password_file` so `glm serve` and `glm worker` start with no interactive prompt.
- **Resumable and locked**: an interrupted `glm cloud create` reuses the tagged database and stored secrets on retry under a per-slug `flock` (`~/.config/google-lm/locks/<slug>.lock`).
- **Destructive deletion is CLI-only**: `glm cloud delete <slug> --confirm-database-name <DB_NAME>` requires the `google-lm-slug` tag, the exact OCI `db_name`, and the managed credential paths before terminating the cloud database and removing local files. The HTTP API (`glm.api.routers.cloud`) exposes only read/discovery routes (`/api/v1/cloud/profiles`, `/api/v1/cloud/databases`) and `POST /api/v1/notebooks/{nb}/cloud/start` for waking a stopped cloud notebook from the web UI.

## Notebook archives (`glm.archive`, `web/src/features/archive`)

- **One `.glma` file = one complete notebook**: `glm archive export` (and `GET /api/v1/notebooks/{nb}/archive`) streams every user table, CLOB, BLOB, and vector table into a single self-checking `.glma` file (`GLMARC\x00\x01` preamble, deflate-compressed records, optional passphrase encryption with Argon2id keys and the STREAM construction over ChaCha20-Poly1305): a header-and-trailer manifest carries per-table row counts and SHA-256 checksums, and the whole file has its own checksum.
- **Consistent snapshot without long transactions**: export increments `archive_clock` in a tiny transaction, reads its `ORA_ROWSCN`, and reads every table `AS OF SCN :scn` across short read calls while the notebook stays usable.
- **Credential safety & cross-embedding restore**: tables or JSON keys marked `glm:archive=credential` (such as `access_tokens` and `studio_feed`) require `--encrypt`, `--without-credentials`, or `--plain-credentials` on export and are skipped on import unless `--with-credentials` is passed. `glm archive import` marks `archive_restore` before touching the target, loads tables in dependency order and checks keyword and nearest-vector search. With verification enabled, it compares row counts and digests against the archive. It supersedes archived rebuilds and queues one `notebook.reembed` job if the target model is incompatible or the restored active set lacks vectors for current passages. It applies any newer local migrations before clearing `archive_restore`.

## Operations & single-host deployment (`glm.ops`, `deploy/`)

- **Single supervisor (`glm up`)**: runs the FastAPI server and background worker in one process tree with bounded exponential-backoff restarts, graceful `SIGTERM`/`SIGINT` drain (`GLM_SHUTDOWN_GRACE_SECONDS`), and a per-notebook worker heartbeat (`ops_worker`, migration `093_operations.sql`) updated at most once per minute.
- **Health and diagnostics (`glm doctor`, `/health`, `/api/v1/system/doctor`)**: `GET /health` is an unauthenticated process liveness check that never opens a database session; `glm doctor` (and owner-authenticated `/api/v1/system/doctor`) runs the registered `CHECK_REGISTRY` checks across configuration permissions, model profiles, service readiness (including the isolated page renderer and backup schedule), database connectivity/schema/session budget, and queue/worker health using at most one diagnostic database session per notebook, each call with a time limit.
- **Installer and service manager (`deploy/install.sh`, `glm service`)**: builds the web application, installs a locked release environment (`uv sync --locked`), verifies host prerequisites (including Node 24 and Linux `libseccomp.so.2` for Pages), prepares `~/.config/google-lm` (`0700`/`0600`), and installs and manages systemd units (user or system) for `glm up` and scheduled `glm archive backup --all`.

Session budget per database for a standard installation:

| Process | Count | Sessions per process |
|---|---:|---:|
| API | 1 | 4 |
| Worker | 1 | 4 |
| CLI doctor | 1 when running | 1 |
| Standalone channel runner | optional | 2 |
| Stdio MCP or other command | each concurrent process | 2 |

The baseline, including a CLI doctor, is 9 sessions. `GLM_POOL_MAX` sets the service maximum;
`GLM_CLIENT_POOL_MAX` sets the other-process maximum. Set `GLM_SERVICE_PROCESSES` (default 2)
and `GLM_CLIENT_PROCESSES` (default 0, excluding doctor) to the expected concurrent counts.
Doctor warns when their configured maxima plus one diagnostic session exceed 80% of
`GLM_SESSION_LIMIT` (24 of 30 by default). The counts are estimates, not an enforced
cross-process budget; include other applications and unexpected concurrent commands when planning.

During migration, allow one additional short-lived session per process and DSN/user pair.
It holds the migration lock across DDL commits and releases the restore fence for steps
that touch `archive_fence`, as described under [Migration and restore locks](#migration-and-restore-locks).
It uses a separate pool so requests can still report a closed fence or a competing migration.
The baseline excludes that session.
