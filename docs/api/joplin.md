# Joplin sync, import and export

A notebook exposes an Oracle-backed WebDAV target. Each Joplin profile syncs with
exactly one google-lm notebook. Desktop and mobile users can create separate
profiles for separate notebooks. The official Web Clipper sends clips to the
active Joplin desktop profile; that profile then syncs the clip here. Terminal
commands do not sync automatically: run `joplin sync`.

After a sync, the worker projects the items and ingests their text into searchable,
citable source versions. Projection is normally queued immediately; allow up to
the scan interval (30 seconds by default), plus worker polling and ingestion time.
Large attachments take longer to extract and embed. If a note does not appear in
search, check `GET /api/v1/notebooks/{nb}/sources`: `status` shows
`pending`, `processing`, `ready` or `failed`, and `status_detail` explains failures.
Check Joplin status for projection backlog, encryption or excluded folders, and
make sure `glm worker` is running against the same database registry as the API.

## Connect desktop or mobile

1. Apply migrations with `glm db migrate <slug>` (or `glm db migrate --all`).
   Run `glm serve` and `glm worker` with the same database registry.
2. Set `GLM_PUBLIC_URL=https://your-host.example` to the externally reachable origin
   (include any deployment path prefix). Terminate TLS at your reverse proxy.
3. Run `glm joplin enable <slug>`, or call the enable endpoint with an owner Bearer
   token or a notebook token with `tokens` authority. Save the returned password;
   its plaintext is returned only once. Run enable again to issue another device
   credential for the same target.
4. Desktop: **Tools → Options → Synchronisation** (macOS: Joplin settings).
   Mobile: **Configuration → Synchronisation**. Select **WebDAV**, and enter the
   exact returned URL, username and password. Check synchronization configuration,
   then synchronize. Keep the URL's generation segment, if present.
5. Keep Joplin end-to-end encryption off for this target if its content should be
   searchable. Encrypted or locked content still syncs verbatim; the notebook cannot
   read it. Notebook-authored notes arrive on the next complete sync (normally every
   five minutes) under `google-lm`, with a `Derived · 衍生筆記` subfolder for model output.

For an existing profile that previously used **WebDAV**, back up/export its notes
first. On **one** authoritative desktop device, select **Re-upload local data to
sync target**, restart as Joplin requests, then sync to the new URL. Other devices
should use fresh profiles after that upload. Mobile and terminal users changing an
existing WebDAV target should use a fresh profile. Never alternate re-uploading
stale copies from several devices. One-shot import below preserves an existing
sync setup if switching targets is undesirable.

### 繁體中文連線說明

1. 啟動 `glm serve` 與 `glm worker`，執行 `glm joplin enable <slug>`，保存只顯示一次的密碼。
2. 在 Joplin 桌面版的「工具 → 選項 → 同步」或手機版的「設定 → 同步」選擇 **WebDAV**。
   輸入回傳的完整網址、使用者名稱與密碼，檢查同步設定後開始同步。
3. 一個 Joplin 設定檔只能同步一本 google-lm 筆記本。多本筆記本請分別建立設定檔。
   Web Clipper 的內容會先進入桌面版目前使用的設定檔，再經由同步送到筆記本。
4. 請關閉此目標的端對端加密，筆記本才能讀取、搜尋及引用內容；加密或鎖定的筆記仍可正常同步。
5. 如果設定檔原本使用 WebDAV，請先匯出備份，再僅從一台資料最完整的桌面裝置執行
   「重新上傳本機資料至同步目標」。完成後，其他裝置使用新設定檔下載。
   手機與終端機切換既有 WebDAV 目標時，請使用新設定檔。
6. 筆記本產生的筆記放在 `google-lm`，模型產生的內容另放在 `Derived · 衍生筆記`。
   下次完整同步時會出現；終端機請手動執行 `joplin sync`。

## Management HTTP API

Base: `/api/v1/notebooks/{nb}/joplin`. These endpoints use the normal **Bearer**
authentication, not DAV Basic authentication.

| Method / suffix | Scope | Result |
| --- | --- | --- |
| `GET` | `read` | Enabled flag, URL, live item counts by type, skip reasons, encryption count/explanation, activity time/user agent, folders and direct note counts, welcome-folder hint, projection backlog and write-back state |
| `POST /enable` | `tokens` | `{url, username, password, instructions: {en, zh-TW}}`; password returned once |
| `POST /disable` | `tokens` | Revoke all tokens carrying `joplin`; retain stored items; DAV returns `503` while disabled |
| `POST /reproject` | `write` | Mark catalogue items dirty and enqueue projection |
| `PUT /exclusions` | `write` | Body `{"folders":["Welcome!","Private/Subfolder"]}`; stores `notebook.settings.joplin_excluded_folders` and schedules reprojection |
| `DELETE /items` | `tokens` | Requires `{"confirm":"<exact slug>"}`; wipe sync files/history, withdraw sync sources, revoke credentials and retire old URL |
| `POST /import?folder=Name/Sub&folder=Other&dry_run=false` | `write` | Raw JEX request body, streamed to disk and Oracle; `202 {job_id}`; job result contains import/unchanged counts and skip reasons |

Exclusion paths are case-sensitive and include descendants. Exclusions suppress
note sources, while retaining sync data. Resources are independent sources and may
be shared by several notes/folders; folder exclusions are not an attachment access
control boundary. Use a separate notebook/profile for content that must not reach
this server. Direct folder counts include trash/conflict notes still present in the
target. Management responses contain no token secrets except the enable response.

A wipe changes the connection URL from `/dav/<slug>/` to
`/dav/<slug>/@<random-generation>/`. Every old generation returns `503`, even after
re-enabling. It never returns an empty listing. Enable again for new credentials,
then follow the single-device re-upload/fresh-profile procedure above. One-shot
imported sources are retained. Disabling alone does not change the URL.

## CLI

```sh
glm joplin status research
glm joplin enable research
glm joplin disable research
glm joplin reproject research
glm joplin import research notes.jex --folder 'Name/Sub' --dry-run
glm joplin import research /path/to/raw-export --folder 'Name/Sub'
glm joplin export research notes.jex
```

Import shares the item parser and projection rules with sync, but never publishes
archive items into the DAV store. IDs identify existing sources; content hashes
identify changed content, including changed resource bytes with unchanged metadata.
A sync-owned item wins over a one-shot import with the same ID. RAW/JEX entries are
validated before database mutation; absolute/traversal names, links, devices,
sparse files, duplicate names and excessive sizes are rejected. Processing commits
per item, so a database failure can leave a partial import; retry is idempotent.
`--dry-run` makes no content changes. API imports are asynchronous; inspect the
normal `/jobs/{job_id}` endpoint for the summary. Successful API imports dispose
of their unshared archive input with a durable job receipt for safe retries.

Export writes JEX with note items, original Joplin IDs where available, referenced
resource bytes/metadata and the original/derived folder distinction. Pending notes
can be exported from their ingestion input. Joplin's own JEX importer generates new
IDs, so repeatedly importing an export **into Joplin** creates duplicates.

## DAV behavior and persistence

The advertised methods are `OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL`.
`PROPFIND` supports Depth 0/1; the XML properties match the study's client parser.
Single-byte-range `GET` is available. `MOVE` returns `405`: the studied driver has
an implementation but no production caller. No redirects, cookies, lock semantics,
conditional writes or revision-chain reconstruction are involved.

Use a nonempty Basic username and a notebook token with the `joplin` scope as the
password. DAV decodes Basic credentials as UTF-8 and compares the password with the
owner secret before checking the publisher prefix or token format. Even an exact
owner match must pass notebook token verification and the scope check. Publisher
credentials are refused with `403 insufficient_scope`.

Missing, malformed or unverifiable credentials and unknown notebooks return the same
`401` with `WWW-Authenticate: Basic realm="google-lm Joplin"`. This includes verification
blocked by missing configuration or session exhaustion. A verified token without
`joplin` receives `403` before readiness. DAV records scoped use even on an unready target.

After authentication and scope checks, DAV returns plain-text `503` errors with a code
in parentheses. Session exhaustion gives `database_unreachable` with `Retry-After: 30`.
Unavailable configuration gives `notebook_configuration_unavailable` without a retry hint.
A pending migration or closed restore fence gives `notebook_needs_migration`. A stopped
database gives `notebook_stopped`. A disabled or retired generation gives
`target_unavailable`. These require intervention. A transient `notebook_unreachable`
includes a 30-second retry hint (60 seconds while a cloud database starts).

Existing directories are virtual and return `405` to `MKCOL`. Missing attachments return
`503` with `Retry-After` so clients retry instead of caching a 404 response as an
attachment. If resource metadata precedes bytes, root listings fail with `503` and
`Retry-After` until the bytes exist. Missing ordinary files return `404`.

DAV 必須驗證筆記本權杖。擁有者密碼無法取代權杖。即使因設定缺漏或連線已滿而無法
驗證，也會回傳 `401`。權杖缺少 `joplin` 權限時，在檢查筆記本狀態前回傳 `403`。
驗證與權限檢查通過後，連線已滿會回傳 `503 database_unreachable` 與 `Retry-After: 30`，
設定無法使用則回傳 `503 notebook_configuration_unavailable`，不附重試提示。

Enable pre-seeds a v3 `info.json` with zero-valued settings timestamps and
`appMinVersion=0.0.0`; client merge writes are stored unchanged. The legacy migration
request sequence is tolerated. The gateway never edits encryption settings, and
`info.json` cannot be deleted. Item-shaped files must have valid UTF-8, property
syntax, a positive `type_`, and an ID matching the filename; otherwise `422` returns
a one-line plain-text explanation. Unknown types are accepted unchanged and skipped
by projection. `If-None-Match: JoplinIgnore-*` is ignored.

`joplin_files` keeps verbatim BLOBs for metadata/housekeeping and references the
foundation's content-addressed `blobs` for attachments. Uploads and downloads use
request-local disk spools. No database connection is held while a client uploads or
downloads. A directory listing uses one indexed, read-consistent SQL statement,
materializes a complete XML spool before sending `207`, then streams the spool.
It cannot return a partial listing on a database read error.

All publications acquire the durable `joplin_state` row lock and retain it through
commit. Mtimes are whole-second logical times, nondecreasing across commits and
strictly increasing on a changed path, including deletion/recreation. Tombstones
and the high-water mark survive deletion/restarts. Identical-byte PUTs are no-ops;
unchanged files retain stable times for localhost's equality-based delta. Logical
time is bounded to five minutes ahead; excess writes return a retryable `503`.
`updated_time` inside server-authored items is a separate millisecond clock, normally
60 seconds behind wall time and always strictly newer than the prior item without
being in the future.

## Concurrent edits / 同時編輯

If two devices edit the same note from the same earlier copy, both PUTs can succeed.
The last successful write to commit supplies the current sync item; the gateway does
not detect or merge the conflict or create a conflict copy.

An overwritten edit that was successfully ingested as a source version remains in
that source's history while the source and version are retained. Open the source in
the web viewer and choose an earlier
**Version**, or use `GET /api/v1/notebooks/{nb}/sources/{source_id}/versions` followed
by `GET /api/v1/notebooks/{nb}/sources/{source_id}/content?version=<n>` (or
`/raw?version=<n>` for its original text). These API routes require `read` scope.

An earlier source version for every overwritten edit is **not guaranteed**: writes
arriving before projection or ingestion completes can be coalesced. The superseded
DAV item bytes are retained separately in the notebook database's `joplin_history`
table until pruning (30 days by default). An owner with database access can inspect
the `data` BLOB for the path `<item-id>.md`; no route or screen exposes that DAV
history. Encryption/locking purges and a Joplin wipe can remove it sooner. Check the
device's own note history or backups if the edit is absent from source versions.

若兩台裝置根據同一份舊筆記各自編輯，兩次 PUT 都可能成功；最後成功提交的寫入會成為目前的
同步項目。閘道不會偵測或合併衝突，也不會建立衝突副本。

如果被覆寫的編輯已成功匯入為來源版本，只要來源與版本仍保留，它就會留在來源歷史中。請在網頁開啟來源，從「版本」
選單選取較早的版本；也可以使用上述 `versions`、`content?version=<n>` 或 `raw?version=<n>`
API 查看，這些路由需要 `read` 權限。

不保證每筆被覆寫的編輯都有來源版本：多次寫入若在投影或匯入完成前發生，可能合併處理。被取代的
DAV 項目原始位元組另存於筆記本資料庫的 `joplin_history` 資料表，保存至清理時（預設 30 天）。有資料庫
存取權的擁有者可查看路徑 `<item-id>.md` 對應的 `data` BLOB；目前沒有路由或畫面可查看這份 DAV 歷史。
加密／鎖定清除及 Joplin 資料清除可能提前移除它。若來源版本中沒有該編輯，請查看裝置本身的筆記歷史或備份。

## Projection / write-back contract for other tasks

- New/changed inputs go through `blobs.put`, a pending source and `source.ingest`:
  `{"source_id","raw_sha256","media_type","reason":"create"|"update"}` with
  `source.ingest:<source_id>:<sha256>` dedupe keys. The ingestion worker extracts,
  chunks and embeds the input, then makes the source `ready`. Source content and
  citation ranges count Unicode code points, including emoji and astral Han.
- Joplin sources carry `metadata.managed_by="joplin"`, `joplin_id`, `folder_path`,
  `tags`, `joplin_origin`, to-do fields, timestamps, `source_url` and `markup_language`.
  Attachments also carry `filename`, `mime`, `size` and `joplin_resource_sha256`.
  The catalogue retains full item properties; the gateway adds no OCR text,
  encryption fields, user data or unused body ranges to source metadata.
  `glm joplin reproject <slug>` replaces the gateway's old metadata without
  re-ingesting unchanged content, while preserving other features' metadata,
  including `han_ratio`, `encoding` and their extraction records.
  Text edits through the source API return **`409 code=source_managed`**.
  The web UI should show “edit this note in Joplin” / 「請在 Joplin 編輯此筆記」.
- Folder/tag changes update metadata in array-DML batches without ingestion jobs.
  Missing folders, trash, conflicts, locks and exclusions have recorded skip reasons.
  Deletion is soft. When projection restores a source, it reuses the source ID, cancels
  older queued or running ingestion requests, and enqueues the current bytes; existing
  versions are retained and unchanged text reuses its version. This also applies when a
  server-published note is restored with exactly its original bytes.
  After the linked source is purged, projecting the byte-identical server-published note
  creates a new source ID and enqueues ingestion; the purged versions are not retained.
  刪除為軟刪除。投影還原來源時，沿用來源 ID、取消先前排隊或執行中的匯入工作，並重新排程匯入目前的位元組；
  既有版本會保留，文字未變時沿用原版本。伺服器發佈的筆記以完全相同的原始位元組還原時也適用。
  若連結的來源已被永久刪除，投影位元組完全相同的伺服器發佈筆記會建立新的來源 ID 並排程匯入；
  永久刪除的舊版本不會保留。
  Encryption/locking purges source
  versions, chunks/vectors, unshared raw ingestion blobs and gateway plaintext history;
  cancels outstanding ingestion jobs; and appends an ID-only audit event. Independently
  referenced blobs are retained for their other owners.
- Document attachments use the actual attachment blob. Images without OCR are not
  sources. Image OCR becomes a text transcript source; document OCR creates an
  additional text transcript with `metadata.joplin_ocr_resource_id`, so scanned PDF
  text is searchable without ingestion knowing Joplin's schema. After projection, a document OCR
  transcript, `metadata.joplin_id` is `ocr:<resource-id>`, separate from client item IDs.
  投影後，文件 OCR 文字稿的 `metadata.joplin_id` 為 `ocr:<resource-id>`，與用戶端項目 ID 分開。
  Transcript sources
  have kind `file`, `provenance="original"`, and follow their resource's
  deletion/encryption state. Both document transcripts and textual image sources
  record `metadata.extraction={"method":"ocr","model":<ocr_driver_id or null>,
  "by":"joplin"}` so the UI can label machine-recognised text that may contain errors.
  Removing recognised text withdraws the OCR source and clears its Joplin extraction
  label; restoring the text restores the source and label.
- `joplin.scan`, scheduled on enable/import, discovers notebook-authored note versions
  without any source-store hook. `joplin.project` drains dirty catalogue rows; the
  scan also closes enqueue/running-job races. Write-back is paused under target E2EE.
- Write-back compares the existing bytes' SHA with the last server publication while
  holding the same lock. A client edit permanently takes ownership and projects to
  the existing source; `derived` provenance remains sticky. Server deletions rewrite
  `deleted_time` (trash), not file deletion. A deleted/trashed server folder is recreated.

Editing an API-created note in Joplin transfers ownership to Joplin, so later API
text edits return `409 source_managed`.

## Feature environment settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `GLM_PUBLIC_URL` | request origin / CLI host+port | Public base URL |
| `GLM_MAX_UPLOAD_MB` | 200 | Shared ingestion/DAV/archive-entry limit in MiB; fractional values such as `0.5` are valid |
| `GLM_JOPLIN_IMPORT_MB` | 2048 | Maximum archive/upload/expanded content size in MiB |
| `GLM_JOPLIN_IMPORT_ENTRIES` | 100000 | Maximum entries/headers |
| `GLM_JOPLIN_SCAN_SECONDS` | 30 | Projection repair and note publication interval |
| `GLM_JOPLIN_HISTORY_DAYS` | 30 | Superseded sync-history retention; worker prunes |
| `GLM_JOPLIN_CLOCK_LEAD_SECONDS` | 300 | Maximum logical mtime lead before retryable failure |
| `GLM_SPOOL_DIR` | foundation private disk cache | Request/job temporary files; choose disk, not tmpfs |

Configure the proxy to pass DAV methods, `Depth`, dot directories and `207`, and to
allow at least the configured upload size. Set ASGI root-path correctly when using
a URL prefix. API/worker pools retain the foundation's small `min=0` pools; budget
all processes against the database's 30-session limit.

## Verification

`make check` excludes the `live` marker. Run `dev/joplin-live.sh` to install the
released npm Joplin terminal client in a temporary directory and test two profiles
on both loopback and the machine hostname. Alternatively set `GLM_JOPLIN_BINARY` to
an existing test installation. It starts/stops actual API and worker processes,
uses random disposable Oracle schemas and ephemeral ports, and checks ingestion
through to ready sources, bilingual/attachment search, exact content
ranges, deletion, cited answers, API-created notes and client ownership transfer.
The model profile contains only the `fake` provider, so no external model is called.
The worker uses its default polling interval, and the test prints sync-to-search
latency for a 2,000-character note. No reference-clone code is copied or executed.

The protocol suite additionally covers timestamp pagination, concurrent writes,
fail-safe deletion, auth/hostile input, range streaming, archive safety, OCR,
encryption purges, write-back ownership, and 10,000-item listing/100 MiB transfer
measurements. Desktop/mobile UI operation, TLS/proxy deployment and Autonomous
latency remain deployment checks; the live test uses the terminal client on local
Oracle Free.
