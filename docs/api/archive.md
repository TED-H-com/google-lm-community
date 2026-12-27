# Notebook archives — API and format

A notebook is one database, so a notebook can travel as **one file**: an archive holds every
table the notebook database owns, with a manifest, checksums and (optionally) passphrase
encryption. People-facing instructions are in [`docs/BACKUP.md`](../BACKUP.md)
([繁體中文](../BACKUP.zh-TW.md)). Code: `server/src/glm/archive`, SQL in
`server/src/glm/store/archive.py`, CLI `glm archive`, web section
`web/src/features/archive`.

## HTTP endpoints

All are **owner only** (owner bearer token or the owner's browser session). Errors are
`application/problem+json` with a `code`.

### `GET /api/v1/notebooks/{nb}/archive`

Streams an archive of the notebook, produced on the fly from a consistent snapshot; nothing is
kept on the server.

| Input | Where | Meaning |
| --- | --- | --- |
| `without_credentials` | query, `true`/`false` (default `true` when unencrypted, `false` when encrypted) | leave out credential material |
| `X-Archive-Passphrase` | header (optional, percent-encoded UTF-8 or ASCII) | encrypt the archive with this passphrase (at least 8 characters) |

The passphrase is never accepted in the address. Browser (cookie) requests must send
`X-GLM-Request: 1`. Credentials are included in a download only when `X-Archive-Passphrase` is
supplied (`without_credentials=false` without a passphrase returns `422 plain_credentials_refused`).
Credential-free exports omit channel chat bindings and pairing codes, including used codes, as
well as the inbox and delivery history that refers to those bindings, and every job whose kind
starts with `channel.`. A row that stays never names one of those jobs: a nullable foreign key
to `jobs` is written null when it names a job the export leaves out. Default restores also omit
these grants and dependent rows from older archives, and delete any `channel.*` jobs those
archives still carry, after clearing the same columns, so the copy cannot act on a chat it no
longer has. The owner must pair chats again. An explicit credential restore retains the grants
and the jobs when they were included in the archive.

Credential-free archives still contain [owner research history](research.md) saved in
this notebook, including quoted text from other notebooks. An owner who restores the
archive can read those copies independently of the original sources.

Response: `200 application/octet-stream` with
`Content-Disposition: attachment; filename="{nb}-YYYYMMDDTHHMMSSZ.glma"` and
`Cache-Control: no-store`.

Errors before the stream starts: `404 notebook_not_found`, `409 restore_incomplete`,
`409 notebook_not_prepared` (needs migration), `422 passphrase_too_short`,
`422 plain_credentials_refused`, `503 snapshot_too_old`, `503 database_unreachable`,
`503 notebook_configuration_unavailable`. The latter also applies to restore status and
restore events when the target's credential configuration cannot be read. If the
database fails or the client disconnects after the `200` stream has started, an HTTP problem
response can no longer be sent: the stream is cut short without the archive's trailer or last
segment, so the partial file fails `glm archive verify` or `import` (`archive_truncated`), and
the server's shielded `finally` block records `archive.export_failed` in the notebook's audit
log. A completed export records `archive.exported` with the actor, the credentials choice,
encryption, rows, bytes and the snapshot SCN. Both export audit records also carry database call
counts, including `flashback_retries`.

### `GET /api/v1/notebooks/{nb}/archive/restore`

```json
{
  "notebook": {"slug": "nb", "state": "ready", "empty": false,
               "content": [{"table": "sources", "rows": 3}]},
  "restore": null
}
```

`notebook.state` is `ready`, `uninitialized`, `needs_migration`, `unreachable` or
`restoring` (an incomplete or running restore is recorded in the notebook). `content` lists
the tables that make the notebook non-empty. `restore` is the running or most recent restore
this server process knows, or one recorded in the notebook's mark (another process, or one that
stopped): a **RestoreStatus**.

### `POST /api/v1/notebooks/{nb}/archive/restore`

Body: the archive bytes (`application/octet-stream`); optional `X-Archive-Passphrase`; optional
query `with_credentials=true` (default `false`: credentials in the archive are left out unless
requested). Browser requests without `Authorization` must send `X-GLM-Request: 1`.
The upload is written to a private temporary file in `GLM_SPOOL_DIR`, verified completely, and
checked against the installation's migrations and the target's state. The restore then starts as a
task in the server process that survives the browser closing. Answer: `202` with a RestoreStatus
(`state: "running"`). The task copies the upload to a private snapshot, verifies it again, and
loads that same snapshot after checking the target schema and quota. The upload and snapshot both
count against the spool limit; if the snapshot cannot fit, the task reports `archive_too_large`
without changing the notebook. Leftover spool files are swept at startup and when a restore ends.
The database quota check conservatively estimates the rebuilt schema, rows, LOBs, and ordinary,
text, and vector indexes; it can refuse a restore that might fit. Available space is the smaller
of the configured database size and the user's default-tablespace quota — unlimited when
`UNLIMITED TABLESPACE` is granted or the quota is unlimited — minus segments the restore does not
drop. Space freed with a dropped parent includes nested tables and index-organized table
overflow and mapping segments. If that quota cannot be read, the restore is refused before anything is deleted, and the
detail says so in English and Traditional Chinese. If rebuilding fails after the
notebook is marked incomplete, the error reports that state and how to run the import again.

Refusals (nothing in the notebook changes): `413 archive_too_large`
(`GLM_ARCHIVE_MAX_UPLOAD_BYTES`, `GLM_ARCHIVE_MAX_SPOOL_BYTES`, or target database quota),
`422 archive_damaged`, `422 archive_truncated`, `422 archive_wrong_passphrase`,
`422 archive_passphrase_required`, `422 archive_not_encrypted` (passphrase supplied for a plain
archive), `422 archive_unsupported`, `409 archive_newer` (made by a newer google-lm; the detail
names the version and migration), `409 schema_mismatch`, `409 notebook_not_prepared`,
`409 notebook_not_empty` (the detail lists what it holds), `409 restore_running`. A notebook
whose earlier restore is incomplete accepts a new restore (it starts over). Replacing a notebook
that holds content is only offered on the command line (`glm archive import … --replace`).

### `GET /api/v1/notebooks/{nb}/archive/restore/events`

Server-sent events. `status` first (the RestoreStatus, or `{"restore": null}` when nothing is
known), `progress` while running (throttled to four per second), and finally `done`
(`state: "succeeded"`) or `failed` (`state: "failed"` or `"incomplete"`, with `error`).
Reconnecting gives the current status again.
Failure details use a fixed description; the original exception is in the server log. Existing
restore marks are also read without returning their recorded error text.

**RestoreStatus**

```json
{
  "id": "01J…", "state": "running", "phase": "loading",
  "archive": {"notebook_title": "研究", "notebook_id": "01J…", "created_at": "…Z",
              "without_credentials": false, "encrypted": true, "bytes": 1234567},
  "progress": {"table": "chunks", "tables_done": 7, "tables_total": 24,
               "rows_done": 12000, "rows_total": 20480, "bytes_done": 3000000,
               "bytes_total": 9000000},
  "verification": {"ok": true, "tables": [{"table": "chunks", "rows": 20000, "ok": true,
                                           "detail": null}]},
  "reembedding": null,
  "error": null,
  "started_at": "…Z", "finished_at": null, "actor": "user:owner"
}
```

Phases: `verifying` (the file), `preparing`, `settling`, `loading`, `checking`, `verifying`
(the database against the manifest), `finishing`, `migrating`, `done`. `reembedding` is set
when the embedding models differ or the restored active set lacks vectors for current passages.

### A notebook whose restore is incomplete

Every other notebook route (`/api/v1/notebooks/{nb}/…`, `/dav/{nb}/…`) answers
`409 restore_incomplete` **to the owner only** with a sentence saying so and how to finish,
instead of serving a half notebook; callers without owner credentials receive the ordinary
unauthenticated/unready response and learn nothing about the notebook. The check reads the
database only when the notebook is already not `ready`, and caches the "no mark" result for
`GLM_READINESS_TTL`.

## Command line

```
glm archive export SLUG -o FILE (--encrypt | --without-credentials | --plain-credentials) [--passphrase-file P] [--overwrite] [--json]
glm archive verify FILE [--passphrase-file P] [--json]          # no database needed
glm archive show FILE [--passphrase-file P] [--json]            # the manifest, readable
glm archive import FILE --into SLUG [--with-credentials] [--replace] [--yes-replace SLUG] [--no-verify] [--json]
glm archive copy SOURCE_SLUG TARGET_SLUG [--with-credentials | --without-credentials] [--json]
glm archive backup [SLUG... | --all] --dir DIR [--keep N] [--encrypt | --plain-credentials | --without-credentials] [--json]
glm archive status SLUG [--json]                                # restore incomplete? empty?
glm archive restore-clear SLUG [--json]                         # clear mark when schema is intact
```

Exit codes: `0` success; `1` the operation failed (database, file system, `snapshot_too_old`);
`2` usage error or passphrase too short; `3` the archive is damaged, truncated, not an archive,
exceeds size limits (`archive_too_large`), or the passphrase is wrong, missing, or supplied for a
plain archive (`archive_not_encrypted`); `4` refused (target not empty, not prepared, newer
archive, schema mismatch, confirmation mismatch, restore running or incomplete). Progress goes to
stderr (one live line on a terminal, one line per step otherwise); results go to stdout, as JSON
with `--json`.

Passphrases come from `--passphrase-file`, `GLM_ARCHIVE_PASSPHRASE_FILE`,
`GLM_ARCHIVE_PASSPHRASE`, or a prompt (asked twice when encrypting) — never from a
command-line value. `--replace` asks for the slug to be typed; scripts pass
`--yes-replace SLUG`. Export refuses an existing destination unless `--overwrite` is supplied;
without it, publication creates the destination atomically without replacing an existing file.

`backup` writes `SLUG-YYYYMMDDTHHMMSSZ.glma` under a unique temporary name
(`.NAME.PID.RAND.partial`, mode 0600), verifies it, publishes it without overwriting an existing
name, and only then removes that notebook's files beyond `--keep N` (newest kept). If a name is
taken, backup tries `-1`, `-2`, and so on before `.glma`; retention orders those counters
numerically. Without a passphrase configured (and
without `--plain-credentials`), `backup` leaves credentials out, prints
`(without credentials: no passphrase configured)` on every run, and includes
`"without_credentials": true, "encrypted": false` in `--json`. It prints one `backup ok:` line
per notebook on stdout and one `backup failed: SLUG: reason` line per failure on stderr, and
exits 1 if any failed. No secrets are printed.

## The archive format (format 1)

```
preamble   "GLMARC" 00 01  + flags (bit 0: encrypted)
plain      deflate(records) + SHA-256 of every preceding byte of the file
encrypted  37-byte parameters | HMAC check (32) | header checksum (32)
           | STREAM segments of deflate(records) | "GLMAEND" 01 + SHA-256 of the segments
records    kind (1 byte) | length (LEB128) | payload
```

Records, in order: `H` header (JSON), then per table `T` (start), `R` rows, `L`/`M` chunks
and end of a large object streamed after its row, `E` (row count and checksum), and finally `Z`
(the trailer, JSON, with every table's count and checksum). Header plus trailer are the
**manifest**: format version, software version, notebook id/title/created time/slug/public URL
(no credentials or database connection addresses), the snapshot SCN and time, the complete migration history
(version, name, checksum), the embedding sets (provider, model, dimensions, table), and for
every table its role, columns (name, Oracle type, value kind, nullability, credential flag)
and parents.

Values in a row are tagged: NULL, text, exact decimal NUMBER (as text — no float rounding),
bytes (RAW, inline BLOB), timestamp text with nine fractional digits and its zone
(`TZR TZD`, so `America/New_York EDT` survives), JSON text (`json_serialize`), vectors as
little-endian IEEE bytes with their storage format (bit for bit), booleans, binary floats.
CLOB and BLOB values up to `GLM_ARCHIVE_INLINE_LOB_BYTES` (256 KiB) travel inline; larger
ones are streamed in `GLM_ARCHIVE_CHUNK_BYTES` (1 MiB) pieces, never whole in memory. NULL and
empty large objects are distinct (an empty CLOB/BLOB is restored with `EMPTY_CLOB()`), as are a
JSON `null` document and SQL NULL. A column type outside this list stops the export with a
message naming the column; nothing is skipped silently.

**Checksums.** Each row's digest is SHA-256 over the canonical bytes of its values in column
order (a large object contributes the SHA-256 of its content; JSON is canonicalised with keys
sorted, so key order does not matter). A table checksum is the row count plus the sum of the row
digests modulo 2²⁵⁶ — independent of row order, sensitive to duplicates. The same digests are
computed from a restored database for verification.

**Integrity without a database.** `glm archive verify` recomputes every row digest against
every `E` record, the trailer against the header, and the whole file against its SHA-256
(plain) or its segment authentication (encrypted). A truncated file and a damaged file give
different errors.

**Encryption.** Argon2id (64 MiB, 3 passes, 4 lanes by default, from the `cryptography`
package) derives a key from the passphrase (NFC-normalised UTF-8, at least 8 characters);
HKDF-SHA256 splits it into a segment key and a check key. The plaintext is cut into 64 KiB
segments sealed with ChaCha20-Poly1305 in the STREAM construction (nonce = 7-byte random prefix
‖ 32-bit counter ‖ last-segment flag; the header digest is associated data), so no plaintext is
released before its segment authenticates, and segments cannot be reordered, dropped or cut.
The HMAC check value tells a wrong passphrase from damage; the header checksum and the footer's
SHA-256 of all segments tell damage and truncation apart. Nothing — title, passages, table
names — is readable without the passphrase.

## What is in an archive, and what is not

In: every table the notebook schema owns, found by walking the data dictionary (`USER_TABLES`,
`USER_TAB_COLS`, `USER_CONSTRAINTS`), with every user column, in an order that respects foreign
keys (parents first; a key inside a cycle, or to the same table, is disabled during loading and
validated afterwards). That includes tables added by features this package has never heard of,
and each embedding set's vector table (named in `embedding_sets.table_name`).

Not in, by rule:

| What | How it is recognised | Why |
| --- | --- | --- |
| Oracle Text index tables and other domain-index structures | `USER_TABLES.SECONDARY = 'Y'` | the database rebuilds them from the data (the text index is synchronised on commit while loading) |
| Vector-index auxiliary tables (`VECTOR$…`) | a table whose name starts with `VECTOR$` and carries `$<table object id>_<index object id>_` for a vector index in `USER_INDEXES` (`INDEX_TYPE = 'VECTOR'`), both ids from `USER_OBJECTS`. The index name is not compared: Oracle cuts a long one to keep the auxiliary name within 128 bytes. `USER_VECTOR_INDEXES` does not exist in this database | the database rebuilds them with the vector index |
| The embedding model, and the `DM$` tables Oracle keeps for it | a mining model in `USER_MINING_MODELS`; its tables are `DM$`, a short type code, and that model name (`SYS.MODELTAB$` is not readable here) | `glm db init` loads the same model in the target, and a restore keeps it |
| Other Oracle-maintained tables, recycle bin, materialized-view containers/logs, nested/temporary/external tables and IOT overflow segments | dictionary properties in `USER_OBJECTS`, `USER_TABLES`, `USER_MVIEWS`, `USER_MVIEW_LOGS` and `USER_EXTERNAL_TABLES` | maintained by the database, or not persistent notebook data |
| The migration journal (`SCHEMA_MIGRATIONS`, `SCHEMA_MIGRATION_STEPS`) | name | recorded in the manifest instead; a restore re-runs the migrations |
| `ARCHIVE_RESTORE`, `ARCHIVE_CLOCK`, `ARCHIVE_FENCE` | table comment `glm:archive=exclude` | bookkeeping of this feature |
| Virtual columns and Oracle's hidden columns | `USER_TAB_COLS.VIRTUAL_COLUMN`, `USER_GENERATED` | computed, not stored |
| Credential material, with `--without-credentials` only | comments (below) | so a copy can be handed over |

Database connection settings, wallets and passwords never enter a notebook, so they are never in
an archive. If a table cannot be classified or its name cannot be represented in an archive,
export stops with a `schema_mismatch` error naming the table.

## Things that describe a moment rather than the notebook

| What | Decision |
| --- | --- |
| Jobs that were **running** at the snapshot | restored as `queued` to run again, lease cleared, `attempts` reduced by one (the interruption does not spend a retry), `progress` reset, `last_error` notes the interruption — a half-done job never looks finished. Handlers are idempotent (at-least-once), so running again is safe. |
| **Queued** jobs | restored as they were; a queued ingestion runs when a worker sees the notebook. A credential-free export leaves out jobs whose kind starts with `channel.`, and writes null for a nullable foreign key that names one of those jobs. A credential-free restore clears those columns and then deletes the jobs, including ones an older archive still carries. |
| Succeeded, failed and cancelled jobs | restored as history. |
| Leases and locks | every nullable column named `LOCKED_BY`, `LOCKED_UNTIL`, `LEASE_UNTIL`, `LEASE_OWNER`, `LEASED_BY`, `LEASED_UNTIL`, or marked `glm:archive=clear`, is set to NULL after the restore. Joplin's sync locks are virtual in the gateway and are not stored. |
| Answers that were being **streamed** | Restored with status `failed` so the thread accepts new questions. This also interrupts pending research answers and clears their generation deadlines. Completed research answers keep their citation snapshots. |
| Schedules | restored as they were, except `last_job_id` when that job is a `channel.*` job a credential-free archive leaves out: the export writes null and a restore without credentials clears it before deleting the job. The schedule stays, so the next time it is due the worker runs it. A missed run is coalesced by the worker as after any downtime. |
| The **audit log** | restored as history (it is append-only, and a restore inserts, never updates), and gains one entry `notebook.restored` with the archive's file name, creation time, notebook title, snapshot, software and schema version, the credentials choice, encryption, whether verification passed, what was replaced (`--replace`), and the actor. |

## Consistency while people keep working

The export commits one tick on the single-row `ARCHIVE_CLOCK` table (created with
`ROWDEPENDENCIES`) and reads that row's `ORA_ROWSCN`: the SCN of its own commit, which needs no
privilege beyond owning the table (`DBMS_FLASHBACK` is not granted to application schemas).
Every table — and every large-object locator — is then read with `AS OF SCN` that number:
flashback queries need no open transaction, so the worker and the API keep writing, nothing is
locked, and every table shows the same moment. Oracle maps SCNs to time with about three seconds'
granularity and refuses a flashback read of a table whose definition changed after that mapped
time (ORA-01466), so right after DDL (a migration, a new embedding set) the export waits until
the SCN's time is past the newest table DDL — typically up to three seconds, never in normal use.

Oracle can also spuriously refuse a first read with ORA-01466 at a valid SCN. The export repeats
that statement at the same SCN for up to about a second before treating a persistent refusal as
real: it retakes the snapshot during acquisition, before delivery, or stops with `snapshot_too_old`
once streaming has begun.

During streaming, if the undo needed to reconstruct that moment is gone (`ORA-01555 snapshot too old`,
ORA-08180/08181) or a table's definition changed during the export (ORA-01466), the export
stops with `snapshot_too_old`, the partial file is deleted (or the download is cut short and
fails verification), and the audit log records `archive.export_failed`. Always Free databases
keep undo for a limited time: export a busy notebook at a quieter time, or retry.

## Restoring

The target must be a notebook database prepared with `glm db bootstrap` and `glm db init`
(schema, text-index preference, embedding model) that holds no content. Only unchanged
initialization rows recorded when the notebook is initialized are ignored (the worker's
transient heartbeat does not change the identity of its initialization row). Other rows,
including schedules, jobs, audit history, singleton tables and tables excluded from the
archive, require replacement confirmation. A notebook initialized before seed tracking may
also require confirmation because its initial rows cannot be distinguished. Steps:

1. The whole file is verified first; a damaged archive is refused before anything is written.
2. Every migration in the archive must exist here with the same name and checksum. An archive
   with an unknown migration was made by a newer google-lm: refused with the version needed.
3. The target must already have all archive migrations. Its trusted schema and credential
   policy are captured before marking it incomplete. The mark and journal sentinel commit
   together. Wait `GLM_ARCHIVE_SETTLE_SECONDS` (default `GLM_READINESS_TTL` + 1), then refuse
   active table writers, running job leases or streaming messages before the first drop.
   Migration 091 adds a database write fence: restore drains admitted transactions under an
   exclusive lock, closes the gate and advances its generation before setting the mark. Every
   process using the registry checks that generation before writing, including work returning
   from a model call without a session. Every schema object except the mark, fence and embedding
   model is then dropped.
4. Exactly the archive's migrations are applied, and the journal entry of the newest one is held
   at a sentinel checksum: the notebook reports `needs_migration` (and `glm db migrate`
   refuses) until the restore finishes. Fresh readiness probes exclude it from workers and APIs.
5. Tables are loaded in dependency order with array inserts (`GLM_ARCHIVE_BATCH_ROWS`, default
   500 rows or 8 MiB per `executemany`), one commit per batch; triggers are disabled while
   loading (they are the migrations' own and would fire on history), identity columns are
   re-synchronised after. Large objects are written in chunks through locators.
6. A keyword search (`CONTAINS`) and a nearest-neighbour search (`VECTOR_DISTANCE`) must each
   find a known passage; then every table is compared with the manifest (row count and checksum;
   `--no-verify` skips this).
7. The moment-describing values above are cleared, the audit entry is added, the journal is
   released, migrations newer than the archive are applied — exactly as an in-place upgrade
   would, data changes included — and the mark is removed.

A restore that stops anywhere after step 3 (killed, database stopped for maintenance, failed
verification) leaves the mark: the notebook is not served (`409 restore_incomplete`,
`glm archive status` exits 4) and running the same import again starts over cleanly from
step 3. A mark updated within `GLM_ARCHIVE_RUNNING_SECONDS` (60 s) means another restore is
still running, and a second one is refused.

**Vectors.** Restore loads vectors bit for bit when the target's provider, model,
dimensions, semantic parameters and (for the built-in ONNX model) immutable model digest
match the archive. Otherwise it creates an empty set for the target model and re-embeds
knowledge-gap vectors before finishing the restore.

Restore supersedes archived rebuilds that were queued or running. It queues one new
`notebook.reembed` job for the target model if the models differ or if any current passage
in a nondeleted source lacks a vector in the restored active set. The restore result gives
the job ID in `reembedding.job_id`, or `reembedding: null` if no rebuild is needed. The jobs list shows progress. Keyword search stays available
while the worker rebuilds the vectors and switches to the complete set.

若模型不相容，系統會在還原完成前重新計算知識缺口向量。還原時會取消封存檔中尚未完成的段落向量重建工作。若模型不相容或使用中的向量集缺少現行段落的向量，系統會為目的端模型排入一項 `notebook.reembed` 工作，並在 `reembedding.job_id` 回報工作 ID。

**Same notebook.** Every id is preserved, so citations (source, version, character range),
saved answers and Joplin item identities are preserved. Stored Markdown remains byte-for-byte
unchanged. Import records its notebook ID, slug and public URL in
`notebook.settings.archive_link_origins`; these records survive a copy of a copy. Note snapshots
add `resolved_links`, a destination map for the editor and viewer. Joplin exports and WebDAV
responses project those destinations without changing stored source versions or sync bytes.
Only matching recorded origins and existing source versions/attachments are projected; other
notebooks and external hosts remain unchanged. Archives predating the public-URL field can prove
relative links only. Imported access tokens work only with
`--with-credentials` and when the export included them.

**Cost on Always Free (13 ms per round trip).** A restore issues about
`(schema objects × 2) + (migration statements × 2) + (rows ÷ 500) × 2 + tables × 3`
calls plus one per large-object chunk; the reports in `REPORT.md` give measured counts.

## For feature authors

Nothing in `glm/archive` needs editing when a feature adds tables: they are archived
automatically. Use table and column **comments** in your migration to tell archives what is
special (the comment may contain other text too):

| Marker | On | Effect |
| --- | --- | --- |
| `glm:archive=credential` | table | credential material: the rows are left out by `--without-credentials` (tables referring to it by foreign key are left out too) |
| `glm:archive=credential` | column (must be nullable) | the value is set to NULL by `--without-credentials` |
| `glm:archive=exclude` | table | never archived (caches, bookkeeping). The data is lost on restore. |
| `glm:archive=seed` | table | identifies a possible initialization table; the marker alone does not prove that its rows are initialization rows for restore admission. |
| `glm:archive=clear` | column (nullable) | describes a moment (a lock, a lease, a session); set to NULL after a restore. Columns named `LOCKED_BY`, `LOCKED_UNTIL`, `LEASE_UNTIL`, `LEASE_OWNER`, `LEASED_BY`, `LEASED_UNTIL` are treated so automatically. |

Example (a channel feature storing bot tokens):

```sql
create table channel_credentials (id varchar2(26) primary key, bot_token clob, …);
-- statement
comment on table channel_credentials is 'glm:archive=credential - bot tokens'
```

Keep credentials in their own table or column: a secret inside a shared JSON document cannot be
separated. Use the column types listed in the format section; anything else stops exports with
a message naming your column. If you create tables outside migrations, only embedding-set vector
tables are recreated by a restore — create tables in migrations. Triggers on your tables are
disabled while a restore loads them.

Job kinds and payloads are restored as data; make handlers idempotent (they already must be,
since leases give at-least-once execution) because a job running at the snapshot runs again.

## Settings (`GLM_ARCHIVE_*`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `GLM_ARCHIVE_PASSPHRASE_FILE` | unset | file whose first line is the passphrase (for timers) |
| `GLM_ARCHIVE_PASSPHRASE` | unset | the passphrase itself (prefer the file) |
| `GLM_ARCHIVE_SETTLE_SECONDS` | readiness TTL + 1 | wait after taking a notebook out of service |
| `GLM_ARCHIVE_RUNNING_SECONDS` | 60 | a fresher restore mark means a restore is running |
| `GLM_ARCHIVE_BATCH_ROWS` / `_BATCH_BYTES` | 500 / 8 MiB | rows per insert batch and commit |
| `GLM_ARCHIVE_FETCH_ROWS` | 500 | rows per fetch round trip while exporting/verifying |
| `GLM_ARCHIVE_INLINE_LOB_BYTES` / `_CHUNK_BYTES` | 256 KiB / 1 MiB | inline vs streamed large objects |
| `GLM_ARCHIVE_CALL_TIMEOUT` | 600 | seconds per database call for archive work |
| `GLM_ARCHIVE_KDF_MEMORY_KIB` / `_ITERATIONS` / `_LANES` | 65536 / 3 / 4 | Argon2id cost (accepted: 8192–1048576 KiB, 1–10 iterations, 1–16 lanes) |
| `GLM_ARCHIVE_MAX_RECORD_BYTES` | 16 MiB | largest single uncompressed record |
| `GLM_ARCHIVE_MAX_LOB_BYTES` | 4 GiB | largest single streamed LOB |
| `GLM_ARCHIVE_MAX_RECORDS` | 25,000,000 | maximum records per archive |
| `GLM_ARCHIVE_MAX_INFLATED_BYTES` | 25 GiB | maximum total inflated bytes per archive |
| `GLM_ARCHIVE_MAX_UPLOAD_BYTES` | 20 GiB | largest archive the HTTP restore accepts |
| `GLM_ARCHIVE_MAX_SPOOL_BYTES` | 22 GiB | maximum total bytes in `GLM_SPOOL_DIR` |


### Take-over resource and recovery details

Export holds one pooled data session for its SCN snapshot; a final audit session is acquired
only after that session is released. Restore holds two sessions (work and independent heartbeat),
so `GLM_POOL_MAX` must be at least 2 for the API and `GLM_CLIENT_POOL_MAX` at least 2 for the CLI.
API 還原的 `GLM_POOL_MAX` 及 CLI 還原的 `GLM_CLIENT_POOL_MAX` 均須至少為 2。
LOB reads/writes have the archive call deadline; the registry
cancels and joins an interrupted driver call before disposing of its session. A failed export
retains `archive.export_started` and, when the database remains reachable, `archive.export_failed`.
A stream already under HTTP 200 ends short; it cannot become a problem response.

The reported 15-second writer stall was not reproduced. In the 200 MiB concurrent-export
measurement, the exporter held no notebook-row lock: maximum writer waits were 1.284 ms
before the snapshot fix and 18.958 ms after it. These shared-machine measurements do not
identify the historical blocker or promise a production latency bound.

The heartbeat commits independently of LOB transactions and covers migration/DDL/search waits.
Before any drop, `restore-clear` can release an intact failed mark. After a partial load, retry
the same archive to go forward; restore a previously verified backup to go back. During the final
migration phase, normal `glm db migrate` followed by `restore-clear` completes recovery. A legacy
mark without a captured trusted schema must be recovered into a newly prepared empty database.

Metadata records and JSON cells are limited to 1 MiB (JSON cells: one million code points),
nesting to 64, table/column counts to 1024. Bind batches count JSON containers and vector buffers.
Spool writes enforce the directory limit under an OS directory lock; live PIDs are never swept.
Temporary files use `GLM_SPOOL_DIR` for uploads/copies, beside the output for exports/backups.
Failures including ENOSPC remove the current partial file; a kill leaves a PID-tagged file for the
next sweep after its process exits. Backups only prune older verified files after a new success.


### Restore generation fence and origin projections (review round 2)

All writer processes must run the updated registry/session code and migration 091. Checkout
adds no statement. The existing physical-session initialization round trip captures generation;
the existing readiness query refreshes it. Each operation retains its original admission even
when the process cache refreshes. A stale cache can cause refusal, never admission to a new
generation. The first write adds one fence statement per transaction (about 13 ms at 13 ms RTT),
amortized across the transaction's statements. DDL, including vector-table creation, briefly
borrows a second session to keep the shared
fence lock across Oracle's implicit commit. Pool acquisition and restore lock waits are bounded.
HTTP requests and worker polls start independent operation scopes. A standalone integration
which deliberately reuses a task across operations must use `glm.archive.fence.operation()` per
operation; otherwise it fails closed after restore and must be restarted. Restart standalone
channel pollers after restoration before resuming intake. Never reset scope inside a model wait
or retry of the same admitted operation.

A failed restore releases interrupted work/heartbeat sessions and writes `failed` through a
fresh session. If that write cannot complete, the owner receives both failures and is warned
that the mark may still say `restoring`. Snapshot preparation includes journal/header/count
reads in a 60-second bounded DDL retry before delivering bytes.

WebDAV GET/HEAD/range responses use projected bytes and exact lengths. For imported `.md` items,
PROPFIND uses the import time as a lower bound on modification time and omits the optional
content-length property, avoiding per-note BLOB reads during directory listing. The underlying
Joplin records remain unchanged. Set `GLM_PUBLIC_URL` to a reachable address for links opened
from an external Joplin client.
