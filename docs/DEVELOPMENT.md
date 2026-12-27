# Development guide to the foundation

## Persistence and connections

All notebook data lives in one Oracle schema/database: metadata, BLOBs, source
versions, chunks, vectors, jobs, schedules, credentials, and audit records. Local
Free development uses a separate schema per notebook; Autonomous deployments use
a separate database connection per notebook. There are no cross-database keys or
central application tables. `databases.toml` is the only persistent bootstrap state.

`glm.config.Settings` reads `GLM_*`. `DatabaseRegistry.entries()` hot-reloads the
registry on mtime/size changes, `connection(slug)` yields an async thin-mode
connection, `probe(slug)` returns briefly cached readiness (`DatabaseInfo`), and `close()` shuts down pools.
Use `force=True` for an explicit recheck and `include_counts=True` only for a listing.
A changed entry invalidates readiness and retires its old pool until existing users finish.
The async session callback sets UTC once per physical connection. Lifecycle operations
invalidate local readiness through process-local hints; connection/schema errors invalidate
it immediately. Counts stay out of the request path. Read-only transactions do not commit. Pools start at
zero sessions; the default maximum per notebook is four for API/worker processes and two
for other processes. Budget every concurrent process against Autonomous's 30-session limit.

| Setting | Default | Purpose |
| --- | --- | --- |
| `GLM_DATABASES_FILE` | `~/.config/google-lm/databases.toml` | Connection registry |
| `GLM_POOL_MAX` | `4` | Maximum sessions per notebook for each API or worker process |
| `GLM_CLIENT_POOL_MAX` | `2` | Maximum sessions per notebook for each other process |
| `GLM_SERVICE_PROCESSES` | `2` | Expected concurrent API/worker processes for doctor |
| `GLM_CLIENT_PROCESSES` | `0` | Expected concurrent client processes for doctor, excluding doctor itself |
| `GLM_CONNECT_TIMEOUT` | `30` seconds | Connect/TLS/acquire deadline |
| `GLM_QUERY_TIMEOUT` | `15` seconds | Per-database-call timeout; probe query budget |
| `GLM_PROBE_TIMEOUT` | unset | Legacy override for probe queries only |
| `GLM_READINESS_TTL` | `10` seconds | Readiness cache lifetime; non-ready results at most 2 s |
| `GLM_SPOOL_DIR` | `$XDG_CACHE_HOME/google-lm/spool` or `~/.cache/google-lm/spool` | Private temporary upload directory |
| `GLM_OWNER_TOKEN` | unset | Owner API bearer secret |
| `GLM_AUTH_DISABLED` | false | Local development bypass |
| `GLM_ONNX_MODEL_PATH` | unset | Verified augmented ONNX file override |
| `GLM_MODEL_CACHE` | `~/.cache/google-lm/models` | Immutable download cache |
| `GLM_ONNX_LOAD_CALL_SECONDS` | `600` seconds | ONNX model installation call budget (`glm.db.settings.OnnxSettings`) |
| `GLM_EMBED_CALL_SECONDS` | `120` seconds | In-database embedding call budget, including batch fetches and session warm-up |
| `GLM_WORKER_CONCURRENCY` | `8` | Global active handlers |
| `GLM_NOTEBOOK_CONCURRENCY` | `2` | Active handlers per notebook |
| `GLM_WORKER_POLL_SECONDS` | `1` | Busy-notebook polling interval |
| `GLM_WORKER_IDLE_SECONDS` | `10` | Maximum idle-notebook polling interval |
| `GLM_LEASE_SECONDS` | `60` | Lease; heartbeat every one-third of this |
| `GLM_SHUTDOWN_GRACE_SECONDS` | `20` | Finish window before cancellation/release |
| `GLM_HOST`, `GLM_PORT` | `127.0.0.1`, `8000` | API binding |

Each registry entry selects exactly one of `password_env`, `password_file`, or
`password`. An Autonomous mTLS entry uses `wallet_dir` containing `tnsnames.ora` and
`ewallet.pem`, a TNS alias as `dsn`, and optionally `wallet_password_env`. These map
directly to driver `config_dir`, `wallet_location`, and `wallet_password`. mTLS is
not exercised by the local Free tests. Wallets and passwords must stay outside git.

`ready` means current migration checksums are present and a notebook row exists;
`needs_migration` means files are missing/mismatched; `uninitialized` means no
journal or no notebook row; `unreachable` includes connection/configuration error
text. Probes run concurrently with separate connection and query deadlines. Pool creation
and closure for a stalled notebook do not hold the registry lock. Failed idle pools
are retired so a stuck handshake cannot prevent the next connection attempt.

## Transactions and repositories

All SQL belongs in `glm/db` and `glm/store`. All repositories are async and take an
`oracledb.AsyncConnection`. DTOs, filters, patches, and pages are in `glm.dto`.
Dates serialize in UTC with a `Z` suffix. IDs come from `new_id()`.

Repository DML **does not commit**. The caller owns the transaction:

```python
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.store import blobs, jobs, sources

async with registry.connection(slug) as conn, transaction(conn):
    raw = await blobs.put(conn, "# 研究筆記".encode(), "text/markdown")
    source = await sources.create(conn, SourceCreate(kind="text", title="研究"))
    await jobs.enqueue(conn, "source.ingest", {
        "source_id": source.id, "raw_sha256": raw.sha256,
        "media_type": "text/markdown", "reason": "create",
    }, dedupe_key=f"source.ingest:{source.id}:{raw.sha256}")
```

A registry connection rolls back uncommitted work on exit. `transaction()` commits
on success and rolls back on exceptions/cancellation; do not nest it. Bootstrap,
migrations, model loading, and embedding-set creation/deletion perform DDL and
commit implicitly: acquire a **dedicated** connection for these operations. Run
schema migrations/init with exclusive operator control, before starting workers.
Do not hold an acquired connection/transaction across network calls or long jobs.

| Module | Main entry points |
| --- | --- |
| `store.notebook` | `get`, `update(NotebookPatch)`; shallow settings merge under lock |
| `store.blobs` | `put(bytes or AsyncIterable[bytes])`, `get`, `stream`, `exists`, `size` |
| `store.sources` | `create`, `get`, `list_sources`, `update`, `set_status`, `soft_delete`, `hard_delete`, `add_version` |
| `store.chunks` | `get`, `neighbours`, `list_version`, `read_range` |
| `store.vectors` | `list_sets`, `get_set`, `active`, `create_set`, `write`, `switch_active`, `drop_set`, `nearest` |
| `store.jobs` | `enqueue`, `claim`, `heartbeat`, `complete`, `fail`, `cancel`, `release`, `requeue_expired`, `get`, `list_jobs` |
| `store.schedules` | `upsert`, `list_schedules`, `list_due`, `mark_run`, `next_run` |
| `store.tokens` | `create`, `verify`, `list_tokens`, `revoke` |
| `store.audit` | `append`, `list_entries` |
| `store.stats` | `get(conn, quota_gb)` |

Lists sort by ascending ULID and return `Page[T]` with `next_cursor`; limits are
1–200. Source lists exclude soft-deleted rows. Metadata is replaced on source
update; notebook settings are merged. Hard deletion cascades versions/chunks/vectors
but preserves shared content-addressed blobs. BLOB streams require an acquired
connection until exhaustion. Upload streams spool temporarily to `GLM_SPOOL_DIR`, created/chmodded 0700, and dedupe
on SHA-256. `TemporaryFile` closes/unlinks on success, exceptions and cancellation.
The default uses the user's cache, never `/tmp`. Configure a disk-backed directory if
`XDG_CACHE_HOME` or the home directory is memory-backed; large uploads must not use
`/dev/shm`/tmpfs. `blobs.put(..., spool_dir=Path(...))` optionally overrides it for a
call. Raw bytes never become persistent filesystem state.

`add_version(conn, source_id, normalized_text, chunk_list, ..., embeddings=...,\
embedding_set_id=...)` validates exact Unicode ranges, locks the notebook/source,
and uses a savepoint to roll back only the append if it fails. Chunks and vectors
use array DML: 2,000 rows require two `executemany` calls, not per-row execution. Supply already
normalized text; offsets are Python code points, not UTF-16 units or bytes. Each
chunk's text must equal `text[char_start:char_end]`. Ordinals start at zero. Same
content hash updates only `last_checked_at`; historical versions/chunks remain
resolvable. For vectors computed before acquiring a connection, always pass the
set ID used for computation: a concurrent model switch then fails safely.

Derived content must use `SourceCreate(provenance="derived")`. Exact nearest search
includes both provenances unless filtered; independent evidence retrieval **must**
pass `SourceFilters(provenance="original")` or enforce an equivalent policy. Search
always excludes historical chunks and disabled/deleted sources. Citation reads
continue to resolve historical versions, including astral Unicode characters.

## Migrations and embeddings

Migrations live in `server/migrations/NNN_name.sql` and ship inside built wheels.
Separate statements with a line containing exactly `-- statement`. Ordinary SQL
trailing semicolons are stripped; PL/SQL blocks retain them. Do not use SQL*Plus `/`.
Numeric gaps are supported, including a missing lower-numbered migration discovered
later. `schema_migrations` stores complete-file hashes; `schema_migration_steps`
stores committed statement hashes. After a statement failure, fix the unexecuted
suffix and rerun. Completed statements and applied files must not change. Oracle
DDL and the subsequent journal insert cannot be atomic across a process/host crash;
inspect dictionary state before manually reconciling an interrupted DDL journal gap.

See `AGENTS.md` ("Seams between features") for the reserved migration number ranges per feature. Once merged, add new migrations instead of editing existing ones.

Each embedding set owns `CHUNK_VEC_<ULID>` with its own dimensioned FLOAT32 vector
column. The first set is active; subsequent sets are inactive. A unique index
prevents two active sets; switching serializes on the notebook row and is
transactional. An active set cannot be dropped. Dropping marks the inactive set
`lifecycle='dropping'` before DDL so a concurrent switch cannot activate it; retry
`drop_set` after an interruption. Populate a new set and validate coverage before
switching. No re-embedding orchestration or vector index is enabled by default.
Exact search works without a vector pool; a later task may add IVF, not default HNSW.

`Embedder` exposes `provider`, `model`, `dims`, `max_input_tokens`, `embed_documents`,
and `embed_query`. `await glm.embed.for_notebook(registry, slug)` selects the active
implementation. `estimate_tokens(text)` is exported by `glm.embed`; budget the complete
`passage: ` prefix, heading, and body against `max_input_tokens=512`. Its heuristic was
calibrated against the model in this database and adds a 20% margin and special-token
allowance. It is not an exact tokenizer: uncommon vocabulary/other languages can differ.

`OracleOnnxEmbedder.prepare` **never truncates the text**. Inputs above the estimated
budget emit `InputTruncatedWarning`; the full input reaches the model, which applies
its own token limit. `embed_documents` returns `EmbeddingBatch`, a subclass of `list`
that preserves existing indexing/iteration/vector use and adds a tuple of per-input
`truncation_flags`. True means **possible model truncation according to the estimate**,
not a server-confirmed truncation count. Flags are attached to each result, so concurrent
calls cannot overwrite them. Fake batches have all-false flags. The old constructor's
`max_input_bytes` argument was removed; `batch_size` and E5 prefix arguments remain.

Normal inputs use 32-input SQL batches. A `JSON_TABLE` CLOB column alone does not solve
Oracle's 4,000-byte conversion inside `VECTOR_EMBEDDING`: batches containing an oversized
input use direct bind queries instead. A 6,000-byte Chinese input is tested and returns
a real 384-dimensional vector without nulling or client truncation.

`OracleOnnxEmbedder.query_sql(text, bind_name)` returns a validated SQL fragment
and prefixed bind map for hybrid search. Assemble retrieval SQL only in the DB/store
layers. The model is schema-local `GLM_MULTILINGUAL_E5_SMALL`, loaded through the BLOB
overload. Fake embeddings are deterministic normalized hash vectors, not semantic
embeddings. Model download/extraction/hash/cache behavior is tested with a local HTTP
fixture; the actual Oracle URL is not contacted by the supplied-model test runs.

## Jobs and extension seams

Add handlers under `glm/jobs/handlers/`:

```python
from glm.jobs.registry import job_handler
from glm.jobs.context import JobContext
from glm.dto import JsonObject

@job_handler("my_kind")
async def run(ctx: JobContext, payload: JsonObject) -> JsonObject:
    await ctx.progress({"completed": 1, "total": 1})
    return {"done": True}
```

Handlers may use `ctx.slug`, `ctx.connection()`, `ctx.progress()`, and
`await ctx.cancelled()`. They must cooperate with asyncio cancellation and make
external effects idempotent: leases provide **at-least-once** execution, not
exactly-once external side effects. A claim increments attempts; completion,
heartbeat, and failure require `(id, locked_by, attempts)` and an unexpired lease.
Claim uses a one-row open `FOR UPDATE SKIP LOCKED` cursor without prefetch.
`claim(..., kinds=handlers.keys())` filters supported kinds before locking. The worker
always supplies this filter; `None` preserves the repository's original unrestricted
behavior for explicit callers. Unsupported jobs retain `queued` and their retry budget.
`glm db check` reports unsupported queued kinds, and the API jobs list annotates them
with `waiting_for_worker=true` relative to the handlers installed in that process.
Unique functional indexing deduplicates non-null keys among queued/running jobs.
Retry delay is `min(3600, 2**attempts)` seconds; expired final attempts become failed.

The worker rotates notebooks for fairness, bounds active handlers, schedules jobs,
reclaims leases, and notices registry changes each poll. Each notebook has an independent
poll task: the run loop does not await a stalled connection before polling healthy
notebooks again. Empty notebooks back off through 2, 4, 8, and 10 seconds by default.
A warm idle poll is one read-only SQL statement; expired readiness adds two probe
queries. With the default 10-second TTL and 10-second maximum backoff, a steady idle
notebook typically needs three statements per ten seconds, with no DML/commit. Queue
maintenance runs only when due.
Work, handler completion and same-process enqueue hints reset the delay. Hints are
best-effort in-memory wakeups, not persisted state; other processes discover jobs within
the idle interval. `tick()` forces a deterministic poll; `tick(respect_backoff=True,
now=...)` exercises the backoff with an injected monotonic clock. It never holds the claim
transaction while a handler runs. SIGTERM/SIGINT stop claims, allow the grace period,
then cancel cooperative handlers and release their jobs without consuming an attempt.
A handler that suppresses cancellation can delay shutdown; process loss falls back
to lease recovery.

Schedule enqueue/advance is one transaction with SKIP LOCKED rows and a stable job
dedupe key. Slow runs do not stack. A spec selects either `interval_seconds` or
`daily_at='HH:MM'` plus an IANA `timezone`. Missed runs coalesce into one job, then
advance from now. Daily spring gaps advance by the DST gap; fall overlaps use the
first occurrence. Init adds a daily 03:00 UTC `keepalive`; **the worker must run** to
keep an Always Free database active.

API routers auto-import immediate modules in `glm/api/routers/` exporting `router`.
CLI modules in `glm/cli/commands/` export a Typer `app`, optionally a `name`.
Handler modules are discovered by their decorators. Modules beginning with `_` are
private; discovery is deterministic. New modules need no central registry edits.

## Storage reporting

Stats measure allocated `USER_SEGMENTS` bytes, joined through `USER_LOBS` and
`USER_INDEXES`, with `USER_MINING_MODELS` identifying ONNX storage. Categories are
disjoint and sum to the schema's allocated segment bytes. BLOB and text categories
include their table/LOB storage; secondary indexes, Oracle Text DR$ tables and
vector auxiliary structures count as indexes. DM$ model segments count as models.
These are allocation estimates, not logical content bytes or an Autonomous billing
meter. Other Oracle-owned structures fall into `other`. Quota is the registry's
configured budget; it is distinct from bootstrap's unlimited schema tablespace quota.


## Test harness

`make check` uses the real local Oracle database. The shared harness creates exact
names `GLMT_` plus 24 random uppercase hex characters. Its six-hour stale sweep is
limited to that naming pattern and excludes every schema with a session. Each live
fixture holds one guard connection throughout its lifetime, even if its application
pool closes; concurrent processes therefore cannot reap a live schema. Oracle's own
refusal to drop connected users closes the candidate-query/drop race. Concurrent
reapers tolerate an already-removed schema. Teardown retries briefly when a timed-out
server call is still exiting, and drops only its fixture's owned schema.

The harness always uses `pytest-disktmp` (or the documented disk fallback). It also
sets `GLM_SPOOL_DIR` under that disk basetemp. The tests wrap real driver calls to count
SQL executions, and read admin-only session statistics to measure network round trips;
these are observations of real Oracle work, not mocked DB results. Production runtime
continues to use only application privileges.

Installing `ffmpeg` and `ffprobe` on `PATH` (or pointing `GLM_STUDIO_FFMPEG` at
`ffmpeg`) enables:
- Runtime Studio audio overviews to normalize compressed provider segments (such as MP3
  streams from `edge-tts`) to 24 kHz mono PCM WAV and encode assembled overviews as
  32 kbps mono 24 kHz MP3 (`audio/mpeg`) with embedded ID3 chapter markers instead of
  uncompressed WAV (`audio/wav`).
- `server/tests/test_studio.py::test_assembly_fallback_timestamps` to verify MP3
  encoding, embedded chapter timestamps/titles via `ffprobe`, and round-trip duration;
  when `ffmpeg` or `ffprobe` is absent, that portion of the test skips with a reason.
  Runtime preflight requires ffmpeg for every speech provider; no WAV fallback is published.

Run `timeout -k 90 1800 dev/drill-upgrade.sh 16907de HEAD </dev/null` from the repository root
to rehearse a live upgrade, code rollback and encrypted and plain restores in a disposable installation.
The script header lists the local Oracle Free credentials, loopback port, ONNX file and build tools
needed for the drill, plus the optional `DRILL_LOG_DIR` for step logs.

Append `--fixture-archive FILE` to rehearse with a trusted plain backup made by the old release
using `glm archive backup --without-credentials`. Allow disk space for a private copy and the
drill's own backups. The old CLI verifies the copy and imports it into the disposable notebook.
The drill defers queued jobs for a day and disables schedules there before starting the worker.
It compares verified table counts before and after upgrade, including the two audit entries made
by the old export. It checks source identities, a stored answer and its citations when available,
then uses a new text source for fake questions. The input file is unchanged. Scratch data is
removed during cleanup. Fixture logs omit raw command output, journal text and notebook content.

## Functional checks and measurements

`make check` excludes `live` and `measure`. Run **`make measure` before a release and
whenever changing the code a measurement exercises** (worker idle polling, large Joplin
transfers/listings, archives, or FK indexes). It runs real-Oracle scale tests, prints timings,
statement counts and memory bounds, and uses the same disk-temp cleanup as the normal gate.
These results depend on host load; retain the command/output with a change. Small functional
counterparts remain in the gate: idle pool release, BLOB bytes/checksum round trips, listing
failure before a 207 response, archive restore verification/citations, and the dictionary FK audit.
Use `./dev/test.sh -m measure -s PATH` to run one measurement file. Tests waiting on workers
observe durable job state and join owned tasks with an overall bound; elapsed sleeps or a
fixed number of ticks are not evidence of completion.

Ordinary queries retain `GLM_QUERY_TIMEOUT` (15 s). Operator migrations, notebook initialization
and the single statement copying a temporary BLOB into durable storage have separate per-call limits:
`GLM_MIGRATION_CALL_SECONDS` and `GLM_BLOB_CALL_SECONDS` (600 s each, OpsSettings).
Creating an index or copying a maximum-size upload is bulk work and can legitimately exceed
a metadata-query budget on a busy database. These contexts restore the caller's timeout on
exit; cancellation still interrupts, joins and discards the session through the registry.
They do not retry a write, alter ordinary read deadlines or extend a job lease. Archive
work retains its existing independent `GLM_ARCHIVE_CALL_TIMEOUT` and heartbeat lease budget.

Migration sessions disable deferred segment creation. New empty tables (and their indexes
and LOBs) therefore allocate storage during DDL, under the migration budget, instead of
making the first source/job insert perform storage allocation under the query budget.
The same dedicated session creates the initial vector table. On local Oracle Free, a new
fake-embedding schema uses about 32 MiB before any source is added. Existing tables and
merged migration files are unchanged; this setting governs newly created objects.

ONNX installation uses `GLM_ONNX_LOAD_CALL_SECONDS` (600 s): loading the 117 MiB model
is bulk DDL and can exceed the 15 s query budget under contention. Inference uses
`GLM_EMBED_CALL_SECONDS` (120 s). The maximum supported batch (256 passages of 512
tokens) needs about 53 s at the measured Always Free rate of 2,500 tokens/s; two minutes
allows twice that work plus a cold session's model initialization. The default batch is
32 passages. These are per-call limits, not permission to hold transactions across jobs.
Both limits accept at least 0.001 s, restore the previous query limit on exit, and preserve
registry cancellation/disposal. Warmed hybrid retrieval keeps the ordinary query limit.

To reproduce contention failures, run `python3 dev/load-check.py --output LOG_DIR LABEL`
with an external `timeout` and stdin from `/dev/null`. It repeats the affected tests while
a second full pytest suite shares the local Oracle container, then stops that load suite
between tests so fixtures can drop their owned schemas. `--attempts 1 LABEL -- make check`
(options before LABEL) measures the complete gate instead. Logs include every attempt and
the load run; completed load suites restart if the measured command is still running.
`--deadline-seconds` bounds each measured command (default 7200); use 14400 for a full
gate on a host where two concurrent suites need more than two hours, and give the outer
timeout enough additional time for fixture cleanup.
