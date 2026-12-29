# HTTP API

All routes live under `/api/v1` unless noted otherwise (top-level protocol surfaces such as `/mcp/{nb}`, `/v1/*`, `/dav/{nb}/*`, and `/health` mount at their protocol roots). Notebooks are addressed as `/api/v1/notebooks/{nb}`, where `{nb}` is the slug in `databases.toml`.

This reference is written in English. Where Traditional Chinese text follows an English paragraph, both describe the same behavior.

## Authentication

Send `Authorization: Bearer <token>` or signed browser session cookies (`POST /api/v1/session`, see [`docs/api/browser.md`](api/browser.md)).

- **Owner token (`GLM_OWNER_TOKEN`)** has every scope across all notebooks and is required for `/api/v1/notebooks`, `/api/v1/notebooks/{nb}/init`, `/api/v1/agent-tokens*`, `/api/v1/openapi.json`, and system/cloud administration routes.
- **Notebook and shared agent tokens** live inside each notebook's `access_tokens` table (stored as SHA-256 hashes) and grant a subset of `read`, `write`, `jobs`, `tokens`, and `joplin`, or the exclusive `ingest` scope with a producer namespace. A shared agent credential minted via `/api/v1/agent-tokens` (or `glm agent-token`) registers the same token `id` and `token_hash` as independent rows across multiple notebooks while keeping scopes, expiry, revocation, producer namespaces, and audit strictly notebook-local. See [Publisher API](api/publish.md) for write-only submission credentials, CAS, receipts and owner controls. The existing `write` scope can return notebook content and is not write-only.
- Setting `GLM_AUTH_DISABLED=1` allows unauthenticated local development and logs a warning at startup.

Failed owner authentication through a bearer credential or browser sign-in, or a Basic
credential compared with the owner token at the publisher gate or on Joplin DAV routes, is
delayed by 0.5 seconds. Each API process holds at most four failures in that delay at once;
further failures receive `429 authentication_throttled` with `Retry-After: 1`. The limit is
shared across these entry points, is kept only in memory, and is not per address. Correct owner
credentials bypass the delay and limit; successfully authenticated notebook credentials
also proceed normally. `glm doctor` warns when a configured owner token has fewer than
32 characters; choose a long, randomly generated token.

The configured owner token is read with surrounding whitespace ignored (an empty value counts as
not set) and is matched before notebook or publisher token shape rules, including the `glmi_`
publisher prefix. Browser sign-in accepts the configured owner string after surrounding
whitespace is removed.

使用 bearer 憑證、瀏覽器登入，或在發布者閘門與 Joplin DAV 路由比對擁有者權杖的 Basic 憑證時，
身分驗證失敗會延遲 0.5 秒。每個 API 行程最多同時延遲四次失敗；其餘失敗回傳
`429 authentication_throttled` 與 `Retry-After: 1`。各入口共用此限制，狀態只保存在記憶體中，
不依位址分別限制。正確的擁有者憑證不受延遲與限制影響；成功驗證的筆記本憑證也照常處理。已設定的
擁有者權杖少於 32 個字元時，`glm doctor` 會發出警告；請使用較長的隨機產生權杖。

系統讀取已設定的擁有者權杖時會忽略前後空白（空白值視為未設定），並先比對擁有者權杖，再套用筆記本
或發布者權杖格式規則，包括 `glmi_` 發布者前綴。瀏覽器登入接受去除前後空白後的已設定擁有者字串。

## Envelopes

- **Lists**: `{"items": [...], "next_cursor": "01..."}` (`next_cursor` is `null` on the final page; `/api/v1/notebooks` uses the last slug as its cursor).
- **Errors**: `application/problem+json` with `type`, `title`, `status`, `detail`, `code`, and optional `instance`. A database error (`database_error`) gives a stable description, the exception class, and the `ORA-` number when Oracle assigned one. The driver message is logged and is not in the body. An invalid value (`invalid_value`) is described the same way, without the exception text. An HTTP error keeps the exception headers, including `Allow` on 405, `WWW-Authenticate`, and `Retry-After`.

  A missing resource uses a fixed description. OpenAI-compatible validation errors also use fixed text; database errors include the exception class and Oracle number without the driver message. Restore status and events use a fixed failure description; the original error is in the server log.

  MCP tool validation errors use a fixed description and log the original exception.

  Joplin validation and upload errors, cloud failures, unavailable page renderers, and busy
  threads use fixed descriptions; their original exceptions are logged. Cloud profile failures
  also use fixed descriptions in the profile list.

  資料庫錯誤（`database_error`）的回應是固定說明、例外類別，以及 Oracle 有給號時的 `ORA-` 編號。驅動程式訊息只寫入日誌，不進入回應本文。無效的值（`invalid_value`）同樣不含例外文字。HTTP 錯誤會保留例外的標頭，包括 405 的 `Allow`、`WWW-Authenticate` 與 `Retry-After`。

  找不到資源時使用固定說明。OpenAI 相容介面的驗證錯誤也使用固定文字；資料庫錯誤包含例外類別與 Oracle 編號，但不含驅動程式訊息。還原狀態與事件使用固定的失敗說明；原始錯誤記錄在伺服器日誌中。

  MCP 工具驗證錯誤使用固定說明，並將原始例外寫入日誌。

  Joplin 驗證與上傳錯誤、雲端作業失敗、頁面轉譯無法使用及忙碌的對話執行緒皆使用固定說明，
  原始例外會寫入日誌。雲端設定檔清單中的失敗說明也使用固定文字。
- **JSON request bodies** reject unknown fields with 422 `application/problem+json`, including nested typed objects; documented free-form maps and external protocol envelopes (platform webhooks, OpenAI compatibility, MCP JSON-RPC) retain their own extension rules.
- **Streams**: `text/event-stream` (`event: <name>\ndata: <json>\n\n`).

When Oracle refuses a notebook session because its session or listener capacity is exhausted,
the API can return 503 with `Retry-After: 30`; retry after that interval. A presented notebook
credential may receive this response before it can be verified. Some multi-notebook operations,
including federated searches when another notebook answers, can instead return partial results.
If no selected search can complete and a notebook refused a session, the search returns 503.
The storage summary returns 503 on a session-capacity refusal, as does checking a browser session
whose notebook cannot be reached for that reason. If session exhaustion prevents
all grants from being created, agent-token creation returns the 503 problem. If another grant was
created or its outcome is unknown, it returns 503 with `Retry-After: 30` and the usual partial
creation result, including the one-time secret; retain it because a grant may already exist.

當 Oracle 因工作階段或監聽器容量已滿而拒絕筆記本連線時，API 可能回傳 503 與
`Retry-After: 30`；請於指定時間後重試。已提供的筆記本憑證可能在驗證前收到此回應。
部分跨筆記本操作（包括其他筆記本有回應時的聯合搜尋）可能改為回傳部分結果。若所選搜尋皆未
完成且有筆記本因容量不足拒絕連線，搜尋會回傳 503。儲存量摘要遇到此情況時會回傳 503；檢查
瀏覽器工作階段時，若其筆記本因相同原因無法連線，也會回傳 503。若工作階段容量不足導致所有代理權杖
授權皆無法建立，建立請求會回傳 503 錯誤；若其他授權已建立或結果未知，則回傳 503、
`Retry-After: 30` 與通常的部分建立結果，包含僅顯示一次的權杖。由於授權可能已存在，請妥善保存。

## Foundation endpoints (`glm.api.routers.core`)

The notebook-list deadline includes the registry lookup. If that lookup does not finish in
time, the list is empty because no configured notebooks could be identified in time. A task
still pending at the deadline is reported as timed out even if cancellation cleanup finishes it.

筆記本清單的期限包含登錄表查詢。若查詢未能及時完成，清單會是空的，因為無法及時得知已設定的
筆記本。期限到時仍未完成的工作會回報逾時，即使取消後的清理期間已完成也一樣。

| Method | Path | Scope | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/health` | none | Process health probe (`{"status": "ok"}`). |
| `GET` | `/api/v1/openapi.json` | owner | Complete OpenAPI schema for client generation (`Cache-Control: no-store`). |
| `GET` | `/api/v1/notebooks` | owner | List configured notebooks and their live database status (`limit`, `cursor`). Every notebook is checked within one 30-second deadline. A notebook that has not answered by then is `unreachable` with `error` `timeout`, so a stopped database does not hold the others. If different connection settings resolve to the same notebook ID, later registry entries include `duplicate_of` with the first entry's slug. A session-capacity refusal returns 503 with `Retry-After`. |
| `POST` | `/api/v1/notebooks/{nb}/init` | owner | Run migrations, ensure the embedding model, and create the `notebook` row (`{title, embedding}`). Missing or unreadable credentials return `503 notebook_configuration_unavailable`; names and paths are logged and are not in the body. A concurrent migration of the same notebook answers `409 migration_running`. A notebook whose restore is not finished answers `409 restore_incomplete`. When no database session becomes free within the connect timeout, the route answers `503 database_error` (title `Database error`, detail `The notebook database is unavailable; try again later`). |
| `POST` | `/api/v1/notebooks/{nb}/migrate` | owner | Apply pending migrations (`{"applied":[migration numbers]}`). A concurrent migration of the same notebook answers `409 migration_running`. A notebook whose restore is not finished answers `409 restore_incomplete`. When no database session becomes free within the connect timeout, the route answers `503 database_error` (title `Database error`, detail `The notebook database is unavailable; try again later`). |
| `GET` | `/api/v1/notebooks/{nb}` | `read` | Read notebook metadata and settings. |
| `PATCH` | `/api/v1/notebooks/{nb}` | `write` | Update `title`, `description`, `icon`, or `settings` (shallow JSON merge). |
| `GET` | `/api/v1/notebooks/{nb}/stats` | `read` | Segment bytes, quota, and row counts. |
| `GET` | `/api/v1/notebooks/{nb}/jobs` | `read` | List background jobs (`state`, `limit`, `cursor`). |
| `GET` | `/api/v1/notebooks/{nb}/jobs/{id}` | `read` | Inspect one job. |
| `POST` | `/api/v1/notebooks/{nb}/jobs/{id}/cancel` | `jobs` | Request cancellation (or cancel a queued job immediately). |
| `GET` | `/api/v1/notebooks/{nb}/tokens` | `tokens` | List token metadata (never plaintext). |
| `POST` | `/api/v1/notebooks/{nb}/tokens` | `tokens` | Create a token; returns plaintext once (`201`). |
| `DELETE` | `/api/v1/notebooks/{nb}/tokens/{id}` | `tokens` | Revoke a token idempotently. |

The notebook list checks every configured database together and waits at most 30 seconds.
A notebook that does not answer in that time is reported as `unreachable` with `error`
`timeout`. Healthy notebooks are not queued behind a stopped one.

筆記本清單會同時檢查每個已設定的資料庫，最多等待 30 秒。逾時未回應的筆記本狀態為
`unreachable`，且 `error` 為 `timeout`。正常的筆記本不會排在已停止的資料庫後面。

On [DAV](api/joplin.md), [MCP](api/mcp.md) and [OpenAI-compatible](api/openai-compat.md)
routes, a notebook token that cannot be verified receives `401`, even on configuration
or session failure. Named routes check scope before probing readiness.
Global routes check each verified grant first. `POST /mcp` requires `read` or `write`,
and `GET /v1/models` requires `read`. They skip grants without the required scope
for readiness probes, caching, listings, session limits and usage tracking.
If grants verify but none qualifies, MCP returns `403 insufficient_scope` and
the model list returns `200 {"object":"list","data":[]}` without `glm_notice`.
Neither response includes `Retry-After`.

DAV、MCP 與 OpenAI 相容端點若無法驗證筆記本權杖，即使因設定缺漏或連線已滿也回傳
`401`。指定筆記本時，通過權限檢查後才會探測可用狀態。全域端點會逐一檢查通過驗證的授權。
`POST /mcp` 需要 `read` 或 `write`，`GET /v1/models` 需要 `read`。權限不足的筆記本
不會列出，也不會影響連線上限的判斷。伺服器不會探測或快取其狀態，也不會記錄使用時間。
若有授權通過驗證，但都不符合權限要求，MCP 會回傳 `403 insufficient_scope`，
模型清單則回傳 `200 {"object":"list","data":[]}`，不含 `glm_notice`。兩者都不附 `Retry-After`。

If a password or wallet-password variable is unset, or a configured credential file is missing,
unreadable, or not UTF-8, an operation requiring that notebook returns
`503 notebook_configuration_unavailable`. The variable name or file path is logged, not returned.
Notebook listings and partial agent-grant or federated-search results identify the affected entry
with the same code while retaining healthy results. A storage listing retains `null` for that
entry and sends `X-GLM-Notebook-Error: notebook_configuration_unavailable`. For a cloud
notebook, a bounded cloud-status hint can accompany the configuration error.

若密碼或錢包密碼環境變數未設定，或設定的憑證檔案不存在、無法讀取或不是 UTF-8，
需要該筆記本的操作會回傳 `503 notebook_configuration_unavailable`。變數名稱或檔案路徑
只寫入日誌，不進入回應。筆記本清單及部分成功的代理權杖或跨筆記本搜尋結果會以相同代碼
標示受影響的項目，並保留正常結果。儲存量清單對該項目維持 `null`，並附上
`X-GLM-Notebook-Error: notebook_configuration_unavailable` 標頭。雲端筆記本的設定錯誤
可同時附帶有時間上限的雲端狀態提示。

Entries with the same DSN and user can share a pool only when their credential sources and wallet
settings match. A direct operation such as initialization returns `503 notebook_configuration_unavailable`
for an alias with different credentials; the conflicting slugs are logged, not returned in the body.

具有相同 DSN 和使用者名稱的項目，只有在憑證來源與錢包設定相同時才能共用連線池。
對使用不同憑證的別名執行初始化等直接操作時，會回傳 `503 notebook_configuration_unavailable`；
衝突的名稱只寫入日誌，不進入回應。

## Shared agent credentials, holder discovery & federated search (`glm.api.routers.agent_tokens`, `glm.api.routers.me`, `glm.api.routers.search`)

All responses on these routes set `Cache-Control: no-store`.

| Method | Path | Scope | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/agent-tokens` | owner | Mint one secret (`kind`: `"standard"` or `"publisher"`) and insert independent grants across 1–64 unique notebooks (`{name, kind, grants: [{notebook, name?, scopes, expires_at?, producer?}]}`). Returns `{id, token, kind, items: [GrantOutcome], next_cursor: null, complete}` (`201` if `complete`, otherwise `200` or `503` on session exhaustion). Plaintext `token` is returned once when a grant may have been created. |
| `PUT` | `/api/v1/agent-tokens/{id}/grants/{nb}` | owner | Copy an existing active grant's `token_hash` from `copy_from` to `{nb}` on the server (`{copy_from, name, scopes, expires_at?, producer?}`); never accepts a client-supplied hash. Writes `token.grant` in `{nb}` only when created (`201`; `200` on exact replay writes no audit row). Returns `{notebook, record, kind}` (`201` created, `200` exact replay, `404` `notebook_not_found`/`token_not_found`, `409` `token_inactive`/`grant_conflict`, `503` `notebook_unavailable` or `notebook_configuration_unavailable`). |
| `GET` | `/api/v1/agent-tokens/{id}/grants` | owner | Inspect all grants (including expired/revoked) for `{id}` across configured notebooks (`{items: [{notebook, record, kind}], next_cursor: null, failures: [{notebook, code}], complete}`). Returns `404 token_not_found` only when every configured notebook answered and none had `{id}`. |
| `DELETE` | `/api/v1/agent-tokens/{id}/grants/{nb}` | owner | Revoke `{id}` in `{nb}` idempotently (`200 {"notebook": nb, "status": "revoked" \| "absent"}`); writes `token.revoke` only when transitioning from active to revoked. |
| `DELETE` | `/api/v1/agent-tokens/{id}/grants` | owner | Revoke `{id}` across all configured notebooks (`200 {items: [GrantOutcome], next_cursor: null, complete}`); writes `token.revoke` only in notebooks where an active grant transitioned to revoked. |
| `GET` | `/api/v1/me/notebooks` | bearer (`standard` or owner) | List verified notebook grants for the bearer sorted by slug (`{items: [{slug, scopes, expires_at}], next_cursor: null, unchecked}`). A standard token runs at most one token `SELECT` for each notebook after the session's admission query, at most four at a time, 3 seconds for each by default and 30 seconds in all. A notebook not checked when the 30 seconds are over counts as not verified; ungranted, revoked, expired, and unknown notebooks are indistinguishable omissions. |
| `POST` | `/api/v1/search` | bearer (`read` on ≥1 grant, or owner) | Federated search across readable notebooks (`{query, notebooks?, k=10, mode="hybrid", include_derived=false, include_curated=true}`) within one shared 30 s whole-request deadline covering verification and search. Records `last_used_at` only for selected readable grants, fuses per-notebook top-`k` hits with equal-rank RRF `1/(60 + local_rank)` (not calibrated across notebooks; ties broken by `-hit.score` then `notebook` slug), and returns `{query, mode, fusion, items, next_cursor: null, notebooks, unchecked, partial}`. A credential that was verified in a notebook, and whose request selected or listed that notebook, has used the grant whether or not the notebook then answers, so recording it shows the owner that the credential was presented. |

Grant copying, inspection, and revocation return 503 with `Retry-After` when a database
refuses a session for lack of capacity. An all-notebook revocation may have already revoked
some grants; it is idempotent and can be retried.

複製、查詢或撤銷授權時，若資料庫因容量不足而拒絕連線，會回傳 503 與 `Retry-After`。
撤銷所有筆記本的授權時，部分授權可能已遭撤銷；此操作具等冪性，可重試。

**Rotation (two steps):** To rotate a shared credential without downtime, create a new credential with the desired grants (`POST /api/v1/agent-tokens` or `glm agent-token create`), update clients to use the new secret, and then revoke the old credential (`DELETE /api/v1/agent-tokens/{id}/grants` or `glm agent-token revoke <id> --all`).

## Feature endpoint documents (`docs/api/`)

Each feature router in `server/src/glm/api/routers/` has its own specification in `docs/api/`:

- [`docs/api/ingestion.md`](api/ingestion.md) — Sources, multipart uploads, text edits, refresh/reprocess, versions, content slices, raw byte ranges, and chunks (`glm.api.routers.sources`).
- [`docs/api/publish.md`](api/publish.md) — Write-only publisher ingestion (`GET /notebooks/{nb}/publish/documents`, `PUT`/`DELETE`/`GET /notebooks/{nb}/publish/documents/{doc_key}`, `/receipts/{receipt}`, `/producer`), producer attestation capability (`can_attest`) and durable notebook `restore_id` (`null` when the notebook was never restored; when `restore_id` changes, the producer re-reads the state of its documents before it writes), and owner hold release/limits (`glm.api.routers.publish`, `glm.api.routers.producers`).
- [Cross-notebook research](api/research.md) — stateless cited answers, owner conversations, historical quotes and live passage checks.
- [`docs/api/answers.md`](api/answers.md) — Model profiles, hybrid search (`/search`), chat threads, streaming cited answers (`/threads/{id}/messages`, `/ask`), and saving answers as derived notes (`glm.api.routers.answers`).
- [`docs/api/studio.md`](api/studio.md) — Studio artifacts (11 kinds including cited table extraction), templates, token estimates, schedules, SSE progress, exports, and private podcast RSS feeds (`glm.api.routers.studio`).
- [`docs/api/pages.md`](api/pages.md) — Interactive visual answer pages, isolated Node/seccomp rendering, page data, feedback, and inline page answers (`glm.api.routers.pages`).
- [`docs/api/notes-editor.md`](api/notes-editor.md) — Milkdown/CodeMirror notes, citation/passage references, backlinks (`/notes/citing/{id}`), attachments, pinning, and inline Q&A (`glm.api.routers.notes`).
- [`docs/api/learn.md`](api/learn.md) — Source and topic watches, Inbox candidates (`accept`/`reject`), Knowledge Gaps, source guides, digests, and notebook quality reports (`glm.api.routers.learn`).
- [`docs/api/ctx.md`](api/ctx.md) — Project context Preview. A bearer-authenticated client can read approved notes at `/ctx/{project}.md` when explicitly enabled.
- [`docs/api/mcp.md`](api/mcp.md) — Model Context Protocol Streamable HTTP endpoint (`/mcp/{nb}`, `/mcp`) and client connection recipes (`/notebooks/{nb}/connect`) (`glm.api.routers.mcp`, `glm.api.routers.connect`).
- [`docs/api/openai-compat.md`](api/openai-compat.md) — OpenAI-compatible `/v1/models` and `/v1/chat/completions` backed by notebook retrieval (`/v1/responses` answers 404 so that clients fall back to chat completions) (`glm.api.routers.openai_compat`).
- [`docs/api/joplin.md`](api/joplin.md) — Joplin WebDAV synchronization target (`/dav/{nb}/*`) and notebook Joplin management/import routes (`glm.api.routers.joplin_dav`, `glm.api.routers.joplin`).
- [`docs/api/channels.md`](api/channels.md) — Messaging channel accounts, pairing, notebook chat bindings, outbound tests, and webhook ingress (`/channels/{channel}/{account}`, outside `/api/v1`) (`glm.api.routers.channels`, `glm.api.routers.channel_ingress`).
- [`docs/api/cloud.md`](api/cloud.md) — OCI profile listing, Always Free database discovery, and waking stopped cloud notebooks (`/notebooks/{nb}/cloud/start`; `allow_paid=true` is required when the database is not Always Free) (`glm.api.routers.cloud`).
- [`docs/api/archive.md`](api/archive.md) — Streaming `.glma` archive download (`GET /notebooks/{nb}/archive`) and verified archive restore with SSE progress (`glm.api.routers.archive`).
- [`docs/api/ops.md`](api/ops.md) — Top-level `/health` liveness probe and owner-authenticated `/api/v1/system/doctor` installation report (`glm.api.routers.ops`).
- [`docs/api/browser.md`](api/browser.md) — Browser session login/logout cookies, CSRF protection, cross-notebook storage summary, schema migration trigger, and static SPA serving (`glm.api.routers.browser`).

## Adding endpoints

Drop a module into `server/src/glm/api/routers/` exporting `router = APIRouter()` (and optional `prefix`, defaulting to `/api/v1`). `glm.api.app:create_app` auto-discovers it at startup.
