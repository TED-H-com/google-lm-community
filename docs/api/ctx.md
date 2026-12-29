# Project context preview

`GET /ctx/{project}.md` gives clients that can set a fixed HTTP header a read-only
Markdown page of approved project notes. The client does not need an MCP implementation.
The route is always mounted and **off by default**.

| Server setting | Default | Meaning |
| --- | --- | --- |
| `GLM_CTX_PREVIEW` | `false` | Set to `true` to serve the preview. |
| `GLM_CTX_MAX_BYTES` | `32768` | Whole page size in UTF-8 bytes, from `4096` to `65536` inclusive. |

## Request and access

```http
GET /ctx/winter-survey.md HTTP/1.1
Authorization: Bearer <credential>
```

Use HTTPS outside a trusted local connection. Send the [MCP](mcp.md) bearer credential
on every request. The preview requires this header even in local development with
`GLM_AUTH_DISABLED`. Browser cookies confer no access. **Credentials in URLs, including
signed URLs, are never accepted.** The endpoint takes no query parameters. A client
that only fetches public URLs cannot read private context.

`HEAD` follows the same checks and audit as `GET`, with an empty response body.
Other methods and invalid paths under `/ctx` return the same `404` before
authentication. When enabled, query strings take precedence on every method.

The project must match `^[a-z0-9][a-z0-9-]{0,62}$`. It filters content and grants no
access. The server checks the credential through the global MCP notebook survey and
uses only ready notebooks with a verified `read` grant. The owner can read every ready
notebook. Revocation takes effect on the next request.

Each item is an enabled, ready, undeleted [publisher document](publish.md) with
`provenance="derived"` and a string in `metadata.producer_metadata.project` equal to the
requested project. Its source version must equal both `current_version` and
`approved_version`. Originals, drafts and superseded versions are excluded. Approval
does not make a model-written note independent evidence.

**MCP subset guarantee.** At generation time the same credential can call
`read_source` on `/mcp` with the linked notebook, source ID and version and receive
`approved: true`. Use the source version for citations. The publisher receipt revision
can differ.

## Page and caching

```http
HTTP/1.1 200 OK
Content-Type: text/markdown; charset=utf-8
Cache-Control: private, no-store
Vary: Authorization
X-Content-Type-Options: nosniff
```

```markdown
# winter-survey

> Approved, curated context from google-lm. Read-only. Generated 2026-12-28T19:00:00Z. Cite by source and version.

## research

- [Site decision](glm://research/sources/01K00000000000000000000001?version=2): Use the northern site for the winter survey. (doc_key `site`, version 2, sha256 `9fb9caa2b23752f6`, updated 2026-12-27)
```

Notebook sections follow slug order. Within each section, the most recently updated
notes come first, with ties broken by ascending source ID. Titles and summaries are
escaped and kept on one line. A summary starts at the beginning of the note, collapses
whitespace, and fits in 280 Unicode code points including any final `…`. The digest
shows the first 16 hexadecimal characters of `content_sha256`. Dates and generation
times are UTC.

When the survey cannot check some notebooks, the footer gives only their anonymous
count. If the next item would exceed the byte limit, the page ends with
`- … <n> more; use MCP search.` Only omitted visible matches count toward `<n>`.
The limit includes headings and the footer. Pages are generated per request.
Clients and proxies must not store them.

## Read audit

Apply `102_read_audit_ctx.sql` before enabling the preview. Each ready notebook
queried for notes gets one [read audit](mcp.md#read-audit) row. Both surface and
operation are `ctx`. The outcome is `not_found` when the notebook has no matching
notes and `ok` otherwise. Only notes on the final page count toward the returned
source IDs (up to 50, with the full count). A valid W3C `traceparent` header is
recorded. Invalid values, client name and protocol version are null. Requests
rejected before the note lookup leave no row. Inspect with `glm audit reads SLUG`.

## Errors

| HTTP status | Meaning |
| --- | --- |
| `400` | `query_not_allowed` for any query string when enabled, before authentication. |
| `401` | Missing, malformed, unknown, expired or revoked credential. Includes `WWW-Authenticate: Bearer`. |
| `403` | A publisher credential (`glmi_`) cannot read context. |
| `404` | Preview off, invalid or unknown project, no readable notebook, or no visible match. |
| `503` | An audit write failed. The page contains only `# Temporarily unavailable` and a newline. |

When disabled the server returns the same `404` before checking credentials or
databases. All these `404` responses use the page headers above and the exact body
`# Not found` followed by one newline.

---

# 專案脈絡預覽

`GET /ctx/{project}.md` 提供唯讀的 Markdown 頁面，內容限於專案中已核准的筆記。
用戶端只要能設定固定的 HTTP 標頭就能讀取，無須支援 MCP。此端點一律掛載，**預設關閉**。

| 伺服器設定 | 預設值 | 用途 |
| --- | --- | --- |
| `GLM_CTX_PREVIEW` | `false` | 設為 `true` 即可啟用預覽。 |
| `GLM_CTX_MAX_BYTES` | `32768` | 整頁的 UTF-8 位元組上限，可設為 `4096` 至 `65536`，含上下限。 |

## 請求與讀取權限

請依上方範例，在每次請求的 `Authorization: Bearer <credential>` 標頭中傳送
[MCP](mcp.md) 憑證。在受信任的本機連線以外請使用 HTTPS。即使本機開發時啟用了
`GLM_AUTH_DISABLED`，預覽仍要求此標頭。瀏覽器 Cookie 無法授權讀取。
**一律不接受網址中的憑證，簽名網址也不例外。** 端點不接受任何查詢參數。
只能擷取公開網址的工具無法讀取私有內容。

`HEAD` 與 `GET` 採用相同的檢查與稽核流程，回應不含內文。其他方法及無效的
`/ctx` 路徑會在驗證憑證前回傳相同的 `404`。啟用時，所有方法都會先拒絕查詢字串。

專案名稱須符合 `^[a-z0-9][a-z0-9-]{0,62}$`，僅用於篩選內容，不會授予權限。
伺服器沿用全域 MCP 的驗證流程，逐本檢查憑證，只讀取已就緒且確認具備 `read`
權限的筆記本。擁有者可讀取所有已就緒的筆記本。撤銷憑證後，下次請求即生效。

每筆內容都必須是已啟用、已就緒且未刪除的[發布文件](publish.md)，
`provenance` 為 `derived`，且 `metadata.producer_metadata.project` 是與專案名稱
完全相同的字串。來源版本須同時等於 `current_version` 和 `approved_version`。
頁面排除原文、未核准的筆記和舊版本。模型撰寫的筆記即使已核准，仍不能視為獨立證據。

**MCP 子集保證。** 產生頁面時，以同一枚憑證在 `/mcp` 呼叫 `read_source`，
傳入連結中的筆記本、來源 ID 與版本，即可讀取該筆內容並取得 `approved: true`。
引用時請使用來源版本，發布收據上的修訂序號可能不同。

## 頁面與快取

頁面格式及回應標頭見上方範例。各區依筆記本代稱排序，區內按更新時間由新到舊排列，
時間相同時按來源 ID 遞增排序。標題和摘要均經跳脫處理並各自維持單行。
摘要取自筆記開頭，合併連續空白後最多保留 280 個 Unicode 碼位，含截短時的結尾 `…`。
雜湊值取 `content_sha256` 的前 16 個十六進位字元。產生時間與更新日期皆採 UTC。

若有筆記本無法完成憑證檢查，頁尾只顯示這些筆記本的總數。若下一筆會超出位元組上限，
頁面以 `- … <n> more; use MCP search.` 結束。`<n>` 只計入讀者有權查看且符合條件、
但未列出的筆記。上限包含標題與頁尾。伺服器每次收到請求時即時產生頁面，
用戶端與代理伺服器均不得儲存回應。

## 讀取稽核

啟用預覽前請套用 `102_read_audit_ctx.sql`。每本已就緒且實際查詢筆記的筆記本都會寫入
一筆[讀取稽核紀錄](mcp.md#read-audit)，介面與操作皆為 `ctx`。若該筆記本沒有符合條件的
筆記，結果為 `not_found`，其餘為 `ok`。來源 ID 只計入最後頁面列出的筆記，最多記錄
50 個 ID，並保留完整總數。伺服器會記錄有效的 W3C `traceparent` 標頭，無效值、
用戶端名稱及通訊協定版本皆留空。查詢筆記前即遭拒的請求不會留下紀錄。
擁有者可用 `glm audit reads SLUG` 查閱。

## 錯誤

| HTTP 狀態 | 說明 |
| --- | --- |
| `400` | 啟用時，任何查詢字串都會在驗證憑證前遭拒，代碼為 `query_not_allowed`。 |
| `401` | 缺少憑證，或憑證格式錯誤、不明、已過期或已撤銷。回應含 `WWW-Authenticate: Bearer`。 |
| `403` | 發布者憑證（`glmi_`）無法讀取專案脈絡。 |
| `404` | 預覽已關閉、專案名稱無效或不存在、沒有可讀的筆記本，或沒有符合條件的可見筆記。 |
| `503` | 稽核寫入失敗，頁面只含 `# Temporarily unavailable` 和一個換行字元。 |

預覽關閉時，伺服器會在檢查憑證或存取資料庫之前直接回傳相同的 `404`。
上述所有 `404` 回應皆使用與成功頁面相同的標頭，內文固定為 `# Not found` 加上一個換行字元。
