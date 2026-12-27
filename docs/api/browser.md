# Browser session and application delivery

All JSON endpoints use `/api/v1` and the foundation's problem response shape.

| Method/path | Request | Response / permission |
|---|---|---|
| POST `/session` | `{"token":"...","notebook":"slug"?}` plus `X-GLM-Request: 1` | Verifies owner or notebook/agent token; optional `notebook` selects a specific granted notebook (otherwise picks the first verified ready slug in sorted order); sets single-notebook `glm_session`; returns session info with `scopes` |
| GET `/session` | none | `{"authenticated":bool,"auth_disabled":bool,"actor":string\|null,"notebook":slug\|null,"scopes":[string]}`; no-store |
| DELETE `/session` | `X-GLM-Request: 1` | 204; clears cookie; no-store |
| POST `/notebooks/{nb}/migrate` | none | `{"applied":[migration_numbers]}`; `409 migration_running` if another migration is running; `409 restore_incomplete` if the notebook's restore is not finished; `503 database_error` (title `Database error`, detail `The notebook database is unavailable; try again later`) when no database session becomes free within the connect timeout; owner only |
| POST `/notebooks/{nb}/archive/restore-clear` | none | Clears an intact archive restore mark (or completes post-load migrations in `phase="migrating"` then clears the mark) and invalidates readiness; `409 migration_running` if another migration is running; owner only |
| GET `/notebook-storage` | none | Object keyed by registry slug, each value a `StorageStats` or null; owner only. One 30-second deadline for the whole request; a notebook that does not answer in time is null. A configuration failure also sets `X-GLM-Notebook-Error: notebook_configuration_unavailable` |

Browser cookies are HMAC-SHA256 signed identity/expiry claims. They do not contain
bearer tokens, database passwords, or notebook content. They are HttpOnly,
SameSite=Strict, Path=/, Secure by default, and host-only (no Domain attribute).
The default lifetime is 12 hours. Notebook-token cookies revalidate expiry,
revocation, and current scopes from the notebook's own database on every request.
No session table or filesystem state is introduced. Token use recording reuses
the foundation's deferred recorder.

Bearer auth continues unchanged and takes precedence. Cookie-authenticated
unsafe requests must carry `X-GLM-Request: 1`; cross-site Fetch Metadata and a
mismatched Origin are rejected as `403 csrf_rejected`. Session creation/deletion
always require that header. No cross-origin CORS access is enabled. Sign-in with
a notebook or shared agent token returns its selected slug because the owner-only
registry list remains owner-only. When `notebook` is omitted, sign-in verifies across
registered notebooks with concurrency four (3 s per-notebook deadline, 30 s whole-request
deadline) and selects the first verified ready slug
in sorted order; when `notebook` is supplied, sign-in verifies only that notebook and
returns generic `401` if the notebook is unknown, ungranted, or not ready. Browser
cookies remain bound to that single notebook; revoking the grant in that notebook
invalidates the cookie on the next request without revoking other notebooks' grants.
Unreachable notebooks do not prevent an owner login.

Failed browser sign-ins share a per-process, four-attempt delay capacity with failed bearer
authentication and Basic credentials compared with the owner token at the publisher gate
or on Joplin DAV routes. Each admitted failure waits 0.5 seconds; additional failures receive
`429 authentication_throttled` and `Retry-After: 1`. Successful authentication is not delayed
or blocked by this limit. The count is in memory and is not separated by client address.

失敗的瀏覽器登入、bearer 身分驗證，以及在發布者閘門或 Joplin DAV 路由比對擁有者權杖的
Basic 憑證，共用每行程四個延遲名額；取得名額的失敗會等待 0.5 秒，
其餘失敗回傳 `429 authentication_throttled` 與 `Retry-After: 1`。成功的身分驗證不會因這項限制
延遲或遭拒。計數只存在記憶體中，不依用戶端位址區分。

`GLM_OWNER_TOKEN` is read with surrounding whitespace ignored; an empty value counts as not set.
Sign-in matches the configured owner token before applying notebook or publisher token shape
rules, even when it starts with `glmi_`.

讀取 `GLM_OWNER_TOKEN` 時會忽略前後空白；空白值視為未設定。登入時會先比對已設定的擁有者權杖，
再套用筆記本或發布者權杖的格式規則，即使以 `glmi_` 開頭亦同。

`GLM_SESSION_SECRET`, `GLM_SESSION_SECONDS`, `GLM_SESSION_SECURE`, `GLM_WEB_DIST`
are in `glm.browser.settings.BrowserSettings`, not the shared Settings class.
Use `GLM_SESSION_SECURE=0` only for local HTTP. A reverse proxy must preserve the
public Host/scheme (configure uvicorn's trusted forwarded headers appropriately).
Cookies are signed with a key derived from both `GLM_SESSION_SECRET` and the owner
token. If the session secret is unset or empty, each application process generates
its own random secret: sessions end on restart and cannot be shared between
processes. Set the same independent, random `GLM_SESSION_SECRET` and owner token
for all workers to keep sessions across restarts and workers. Changing either
value invalidates existing cookies. Logout is browser-local; revocation/rotation
is global. `glm doctor` reports whether its environment supplies the secret.

The storage endpoint avoids one browser request per notebook card. It checks every
notebook within the same 30-second deadline as the notebook list, so a stopped
database does not hold the others. A value of null means storage could not be
measured in time, or the notebook is uninitialized, migrating, or unreachable, or
the measurement failed; registry state remains the source of its reason.
The deadline includes registry lookup. If lookup times out before any slugs are known, the
storage result is an empty object. A measurement still pending at the deadline remains null
even if it completes during cancellation cleanup.

儲存摘要與筆記本清單共用 30 秒的請求期限，並同時檢查每個筆記本，因此已停止的資料庫
不會拖住其他筆記本。值為 null 表示未能在期限內量測、筆記本尚未初始化、正在遷移、
無法連線，或量測失敗；原因仍以登錄表的狀態為準。
期限包含登錄表查詢；若查詢逾時而尚未取得筆記本名稱，儲存摘要會是空物件。期限到時仍未
完成的量測會維持 null，即使取消後的清理期間已完成也一樣。

The migration endpoint uses the existing additive migration runner and invalidates
readiness afterward. Run migrations under exclusive operator control, as with the
foundation CLI. If the notebook's password or wallet-password variable is unset or its
credential file is missing, unreadable or invalid UTF-8, migration returns
`503 notebook_configuration_unavailable`; names and paths are logged, not returned.
A named-notebook sign-in returns this error when its credentials cannot be resolved; a
global sign-in does so when no grant can be verified and a configuration error was found.
For this configuration error, `GET /notebook-storage` returns `null` for the affected
notebook, keeps the other results and sets the `X-GLM-Notebook-Error` header.
A concurrent migration of the same notebook is refused with
`409 migration_running`. A notebook whose restore is not finished answers `409 restore_incomplete`
on `POST /notebooks/{nb}/migrate` and on `/init`. When no database session becomes free within the connect timeout, both answer `503 database_error` (title `Database error`, detail `The notebook database is unavailable; try again later`). Browser initialization uses the existing `/init`
endpoint, and a concurrent `/init` answers `409 migration_running` as well; embedding
model upload can take a minute, and the dialog stays busy until the request returns.

若筆記本的密碼或錢包密碼環境變數未設定，或憑證檔案不存在、無法讀取或不是 UTF-8，
遷移回傳 `503 notebook_configuration_unavailable`。名稱與路徑只寫入日誌，不進入回應。
指定筆記本登入時若無法取得憑證，會回傳此錯誤；全域登入若找不到可驗證的授權且遇到設定
錯誤，也會回傳此錯誤。儲存量清單保留其他結果，並以 `X-GLM-Notebook-Error` 標頭標示。

`glm serve` serves static files at `/`, then falls back to index.html for application
history routes. The fallback is served only when `index.html` resolves to a file inside
the distribution root. `/api`, `/dav`, `/mcp` and their descendants are reserved and never
fall back. Missing assets return 404, paths cannot escape the distribution root,
hashed assets get one-year immutable caching, and HTML gets no-store. The shell
sets a CSP with self-only scripts/connections (plus SHA-256 hashes for the page-renderer
bridge and `index.html`'s self-contained startup notice), no objects/base/frame ancestors,
self-only frames/media, self/data images and fonts. Inline styles are allowed for
Radix positioning, math layout, and dynamic meters; arbitrary inline scripts and eval are
not allowed. All fonts are local. No build: a small plain HTML build-instructions
page. Built assets are under `glm/web_dist` or `GLM_WEB_DIST`.
An index symlink loop makes the index unavailable: safe assets still work, and history or
direct index requests show the build instructions. Other symlink-loop paths return 404.

`index.html` 的後援只在該檔案解析後是發行根目錄內的檔案時才提供。路徑不能逃出發行根目錄。
若 index 符號連結形成迴圈，該檔案視為無法使用：安全的資源檔仍可讀取，歷史路徑與直接請求
index 會顯示建置說明；其他符號連結迴圈路徑回傳 404。

Default model choices use the answers API's nested notebook settings keys
`models.chat` and `models.fast`. The browser preserves other keys in `models`
when saving these choices. The old browser-only `chat_model`/`fast_model` keys
are no longer written. The chat request's explicit `model` uses the selected
profile name returned by `/models`.

## Permission refusal and reauthentication

A validly signed, unexpired notebook session cookie on an owner-only route receives
`403 insufficient_scope` from its claims, without checking the underlying token or opening
a database, even if that token has been revoked. Expired or invalid cookies receive
`401 unauthorized`. An opaque non-owner bearer is not checked there and receives 401;
a publisher bearer is rejected with 403 by the publisher gate. Routes requiring notebook
scopes continue to verify the session token in its notebook.

The shared browser HTTP error path checks `/session` once for concurrent 401s,
including streaming handshakes and XHR uploads. If the session is valid, it reports
permission refusal (403) without signing out or remounting the page. An expired
session shows one sign-in form at the same address; React Activity suspends the
existing page and keeps its in-memory forms, including extension forms. A failed
session check shows a connection error with Retry. Reauthentication refreshes
server queries without deleting drafts; explicit sign-out clears the application.

## Source content window structure

`GET /api/v1/notebooks/{nb}/sources/{source_id}/content` enriches `structure` with
`format` (`"markdown"` or `"plain"`), `open_fence` (active code fence string or `null`),
`starts_mid_line` (`true` when `start > 0` and `text[start - 1]` is not `\n`), and
`ends_mid_line` (`true` when `end < total_chars` and the window cuts off inside a line
before its line break), alongside `sections` and any extractor-provided `units`.
The text slice and all Unicode code-point offsets (`start`, `end`, `char_start`,
`char_end`) are unchanged.

The startup notice hash is computed from the trusted distribution's `index.html`
when it is served, including direct `/index.html` and history routes. Rebuilding or
editing the notice does not require a Python hash update. The 4-second watchdog and
reload button run without the application bundle or its stylesheet; the phone
reload target is 44px.

For a restore that failed during its final migration, `restore-clear` applies
remaining migrations and clears the failed mark only after the archive service
validates the complete migration journal and notebook. It does not renew that
failed mark as a running restore. Active restores and partial data loads are still
refused.
