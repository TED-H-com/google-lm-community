# Community edition changes

## 1.2.0

### 查核用戶端讀取的資料

- 本機 stdio 連線會在[筆記本待遷移](docs/api/mcp.md#local-notebook-readiness)時暫停直接讀取。遷移完成後可在原連線重試。
- 用 `./quickstart glm audit reads welcome` 查看最近的 MCP 讀取紀錄。每本筆記本會記下身分、操作、結果與最多 50 個相異來源 ID。紀錄不含提問與原文。一般 REST 讀取不在稽核範圍內。詳見[讀取稽核與例外情況](docs/api/mcp.md#read-audit)。
- MCP 的 `get_source` 可列出最近 20 個版本。比對搜尋結果、來源版本與[發布收據](docs/api/publish.md)的 `content_sha256`，即可確認擷取後的全文是否相同。通過權限範圍檢查後，找不到、已刪除或無權讀取的來源都回傳 `not_found`。
- [專案脈絡預覽](docs/api/ctx.md)預設關閉。啟用後，用戶端可帶 Bearer 權杖讀取已核可的最新專案筆記。筆記仍屬衍生內容。

**升級前請先[備份](docs/BACKUP.zh-TW.md)。** 此版新增遷移 101、102。更新程式後，重啟 `./quickstart` 會更新 `welcome`。自行管理的其他筆記本請依[升級說明](docs/INSTALL.zh-TW.md)執行 `glm db migrate --all`。

### Check what a client read

- Local stdio sessions pause direct reads while a [notebook needs migration](docs/api/mcp.md#local-notebook-readiness). Retry in the same session after migration.
- Run `./quickstart glm audit reads welcome` to inspect recent MCP reads. Each notebook records the caller, operation, outcome and up to 50 distinct source IDs. Queries, passage text and ordinary REST reads stay out of this log. See [audit coverage and limitations](docs/api/mcp.md#read-audit).
- MCP `get_source` lists the latest 20 versions. Compare `content_sha256` on search hits, source versions and [publisher receipts](docs/api/publish.md) to check that the full extracted text matches. After scope checks, missing, deleted and inaccessible sources all return `not_found`.
- [Project context Preview](docs/api/ctx.md) is off by default. Once enabled, clients with a bearer token can read current, approved project notes. They remain derived content.

**[Back up](docs/BACKUP.md) before upgrading.** This version adds migrations 101 and 102. After updating the code, restart `./quickstart` to migrate `welcome`. For other notebooks, follow the [upgrade guide](docs/INSTALL.md) and run `glm db migrate --all`.

## Initial public preview

The 1.1.0 research engine supports source ingestion, cited answers across notebooks, saved conversations and Studio tables. Community tools add a local setup with example data, imports from storage providers, encrypted archive copies and offline archive search. See [known limitations](docs/ROADMAP.md).

社群預覽版沿用 1.1.0 研究核心，提供資料匯入、跨筆記本問答、引用、對話記錄與 Studio 表格。新增本機快速啟動、範例、雲端檔案匯入、加密備份與離線搜尋。詳見[已知限制](docs/ROADMAP.zh-TW.md)。
