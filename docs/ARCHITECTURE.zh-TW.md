# 架構

`google-lm` 是自架的研究工作區，採用**一本筆記本 = 一個 Oracle AI Database schema** 的設計，且 **Oracle AI Database（26ai）是唯一的持久層**。

## 原則

1. **所有資料皆存於筆記本資料庫。** 原始檔案（`BLOB`）、擷取文字（`CLOB`）、段落、384 維嵌入向量（`VECTOR(384, FLOAT32)`）、Oracle Text 全文索引（`WORLD_LEXER`）、對話紀錄、成品、互動頁面回饋、Joplin 同步項目、通訊頻道綁定、工作佇列、排程、Bearer 權杖與稽核紀錄，全部都是同一個 schema 中的資料表。單一 ACID 交易即可同時涵蓋中繼資料、文字與向量。
2. **自給自足的筆記本。** 沒有任何資料表會跨資料庫參照。搬移或備份筆記本，就是以 `glm archive` 將該 schema 匯出為封存檔（`.glma`）。應用程式唯一的資料庫外狀態是位於 `~/.config/google-lm/` 下的設定（列出資料庫連線、密鑰及密碼檔與錢包位置的啟動設定檔 `databases.toml`、模型供應商設定檔 `models.toml`、通訊通道帳號設定檔 `channels.toml`，以及服務環境設定檔 `service.env`）——其中不含任何筆記本內容——以及 `~/.cache/google-lm/models/` 下快取的 ONNX 模型檔。由於通訊通道帳號屬於安裝環境而非單一筆記本，且同一個帳號可服務多本筆記本的對話，搬移或還原筆記本至新環境時，目標環境必須在 `channels.toml` 設定對應的通道帳號，原有的對話綁定才能運作（`glm doctor` 會列出帳號未在此主機設定的綁定）。
3. **符合 Always Free 26ai 資源限制。** 執行期無須 `SYSDBA` 權限，使用 `python-oracledb` thin 模式與 asyncio 按需開啟連線。API 和背景工作程序每本筆記本預設最多四條連線，其他程序預設兩條。跨程序的資料庫上限為 30，模型呼叫或長時間工作期間不保留交易。
4. **證據來源追溯。** 來源資料列帶有 `provenance IN ('original', 'derived')`。原始來源經機器轉換的結果（PDF／Office 文字擷取、ASR 語音轉錄、字幕、視覺 OCR）仍維持 `'original'`，並在 `metadata.extraction` 記錄轉換方式。由模型產生的輸出（儲存的回答、摘要、消化報告、Studio 成品）則標記為 `'derived'`，絕不計為獨立證據：證據判斷（`Message.evidence`）僅計算 `'original'` 引用，絕不將 `'derived'` 內容計入證據等級。當衍生來源的目前版本經筆記本擁有者核可（`POST /sources/{id}/approve`）或由具備核可能力的發佈者隨版本聲明核可（`publish_producers.can_attest = 1`、`approved: true`）時，即成為已核可筆記（`sources.approved_version = sources.current_version`）。單一筆記本搜尋（`POST /api/v1/notebooks/{slug}/search`）預設為 `include_derived=true`，因此會回傳衍生來源的命中結果並標記其 `provenance`（呼叫端傳入 `include_derived=false` 時只回傳原始段落，已核可筆記僅在 `include_curated=true` 時才納入）；代理程式與跨筆記本搜尋（`POST /api/v1/search`、MCP `search` 與 `search_notebooks`）預設納入已核可筆記（`include_derived=false, include_curated=true`），且已完成的回答除了 `evidence` 外，亦回報三分類的 `support`（`original`、`curated`、`derived`）。每筆引用皆可解析回以 Unicode 碼點計算的 `(source_id, version, char_start, char_end)`。

## 資料表結構（`server/migrations/001_core.sql`–`102_read_audit_ctx.sql`）

### 核心資料表（`001_core.sql`）

- `schema_migrations` — 已套用的遷移版本與 SHA-256 校驗碼（由遷移程式 `glm.db.migrations` 在第一個遷移之前建立）。
- `notebook` — 單列資料表（`CHECK (singleton = 1)`），儲存標題、說明、圖示與 JSON 設定。
- `embedding_sets` — 已註冊的嵌入設定（`provider`、`model`、`dims`、`distance`、`table_name`、`is_active`）。每個設定集皆有專屬的向量資料表 `chunk_vec_<set id>`（`VECTOR(dims, FLOAT32)`），由 `glm db init` 建立；向量搜尋採用精確計算（`VECTOR_DISTANCE`），不建立近似向量索引。
- `blobs` — 以 SHA-256 為鍵的內容定址 `BLOB` 儲存區；只有在沒有任何資料列再參照時才會刪除（否則外鍵會拒絕）。
- `sources` 與 `source_versions` — 來源目錄與不可變的版本歷史（`text_content CLOB`、`structure JSON`）。
- `chunks` — 段落切片（`char_start`、`char_end`、`heading_path`、`page_from`、`page_to`、`anchor JSON`），具備 Oracle Text 全文索引 `chunks_text_idx`（`CTXSYS.CONTEXT`、`GLM_LEXER` 設為 `WORLD_LEXER`、`SYNC (ON COMMIT)`）。
- `threads`、`messages` 與 `message_citations`（`020_answers.sql`）— 對話輪次與其引用，每筆引用一列。
- `artifacts` — 產生的成品輸出，受限於 `provenance = 'derived'`（`065_studio.sql`）。
- `jobs` 與 `schedules` — 由資料庫支撐的工作佇列與 cron 排程器。
- `access_tokens` 與 `audit_log` — 經 SHA-256 雜湊的 Bearer 權杖與僅限附加的稽核軌跡。

### 功能遷移（`010`–`102`）

- **擷取、保存期限、OCR 與筆記核可（`010`–`017`、`glm.ingest`）** — `source_ingest_requests`（請求防護、原始位元組保留，以及透過 `017_ingest_reprocess.sql` 的 `reprocess_by` 記錄延後的重建請求）、用於網址原始檔被取代後滾動保留的 `raw_content_sha256` 與 `raw_released_at`、每日 `ingest.maintain` 排程、逐頁視覺 OCR 檢查點資料表 `source_ocr_pages`、發佈者命名空間／文件／收據（`015_publish.sql`），以及衍生來源核可機制（`016_curation.sql`：`publish_producers.can_attest`、`sources.{approved_version,approved_at,approved_by,approved_via}`，以及在 `current_version` 推進時自動清除過期核可的 `sources_approval_current` 觸發器）。
- **回答與檢索（`020`、`glm.retrieve`、`glm.answer`）** — 結合資料庫內 `VECTOR_DISTANCE` 與 Oracle Text `CONTAINS` 的混合式 RRF 檢索、查詢擴展、SSE 串流回答，以及引文與字元位移的引用驗證。[雙語檢索規劃 Preview（試演）](EVALUATION.md#preview-bilingual-retrieval-planning)和首輪只翻譯的選項預設都關閉。
- **[跨筆記本提問](api/research.md)（`022`、`glm.research`）** — `POST /api/v1/ask` 與全域 MCP 工具 `ask_notebooks` 逐本檢查讀取權限，回傳回答後不儲存對話。只有擁有者可以儲存或存取[研究紀錄](adr/0001-research-history.md)。`research_threads`、`research_messages` 和作答時的引用快照都保存在指定的同一本筆記本。SQL 陳述式和交易都不跨資料庫。每次追問會重新檢索段落。
- **Joplin 同步閘道（`030`–`031`、`glm.joplin`）** — WebDAV 同步目標（`/dav/{nb}/`），在 Oracle 內儲存 Joplin 項目、鎖定與資源，並透過 `source.ingest` 將筆記與附件投影至 `sources`。
- **MCP 與 OpenAI 相容介面（`040`、`glm.mcp`、`glm.openai_compat`、`glm.connect`）** — Streamable HTTP（`/mcp/{nb}`）與 stdio（`glm mcp`）MCP 伺服器、用戶端連線設定產生器（`glm connect`），以及相容於 OpenAI 的 `/v1/models` 與 `/v1/chat/completions`（`/v1/responses` 會回傳 404，使 Joplin 等用戶端自動退回使用對話補全介面）。
- **通訊協定驗證** — DAV、MCP 與 OpenAI 相容 HTTP 端點若無法驗證筆記本權杖，即使因設定缺漏或連線已滿也回傳 `401`。發布者憑證仍會遭明確拒絕。指定筆記本時先檢查權限，權限不足便回傳 `403`。在這些具名端點，權限足夠的權杖或已驗證的 MCP／OpenAI 擁有者遇到連線已滿時會收到 `503 database_unreachable` 與 `Retry-After: 30`，遇到設定錯誤時則收到 `503 notebook_configuration_unavailable`，不附重試提示。DAV 即使收到與擁有者密碼相同的 Basic 密碼，仍須驗證筆記本權杖與 `joplin` 權限。
- **全域通訊協定清單** — `POST /mcp` 接受具有 `read` 或 `write` 權限的授權，`GET /v1/models` 則要求 `read`。兩個端點都先篩選通過驗證的授權，再探測或快取筆記本狀態、列出筆記本、判斷連線是否已滿及記錄使用時間。若無任何授權通過驗證，會回傳 `401`。若有授權通過驗證，但都不符合權限要求，MCP 會回傳 `403 insufficient_scope`，模型清單則回傳 `200`，`data` 為空陣列且不含 `glm_notice`。有符合要求的授權時，清單才會匿名統計其他無法完成驗證的筆記本。有權限的筆記本（擁有者則為任一本）連線已滿時，只有在沒有任何筆記本可用的情況下才會回傳 `503 database_unreachable` 與 `Retry-After: 30`。
- **通訊軟體通道（`045`–`048`、`glm.channels`）** — Telegram、LINE、Discord 與通用 webhook 配對碼、對話綁定、入站訊息去重，以及出站投遞工作（帳號憑證儲存於 `~/.config/google-lm/channels.toml`）。部分筆記本無法連線時，可在尚未交由平台重送前拒絕尚未寫入的訊息；確認收件須有已提交的收據、已送達的回覆，或已記錄的永久傳送失敗。未符合上述條件時，全部無法連線、HTTP 期限內尚未受理、回覆暫時傳送失敗及 128 個受理作業上限，皆保留重送機會（HTTP 503；輪詢保留位置）。多事件請求須每則都有結果才確認；延後傳送的結果以行程內快取確認一次重送，上限 128 筆、300 秒，逾期、淘汰或重啟後會重新處理。提交結果不明時僅告知尚未確認，不會拒絕；訊息識別碼在行程內最多保留 128 筆、300 秒。Discord 閘道事件無重送機制，確定未受理時才拒絕。出站呼叫總期限預設為 40 秒；Runtime.close() 含介面卡清理最多等候 5 秒，未完成的工作會取消。背景工作達 128 個時略過等候通知。 Telegram 輪詢保留聊天室內的順序，更新延後時仍處理同一批最多 100 筆更新中的其他聊天室。每帳號以行程內集合記住後方已完成更新，直到輪詢位置越過才移除；當前批次外的完成紀錄最多 100 筆，超額時移除最早完成的一筆並記錄 DEBUG；整批已滿時等候首筆未完成更新，並回報 `window_stalled:<更新識別碼>`。重啟後沿用既有收據，但沒有收據的回覆與通知可能重複（詳見通道 API 文件）。 Telegram 已移除但尚未完成的更新，會從行程記憶體先於同聊天室後續更新重試，不再擋住平台的輪詢位置；轉入記憶體時以 WARNING 記錄重啟會遺失的風險。除了當前批次最多 100 筆外，這份記憶體每帳號最多 100 筆，帳號狀態以 `retained=N` 顯示筆數；超額時放棄最早取得的更新，並以 WARNING 記錄遺失。平台已移除的更新在重啟後即遺失。指令重送超過掃描額度時會收到限流通知，收據、工作與選用狀態不變。
- **自我更新學習迴圈（`050`–`053`、`glm.learn`）** — 來源與主題監看、收件匣候選項目（`accept`／`reject`）、由低信心或無法回答之問題歸納出的知識缺口、來源導讀、消化報告，以及筆記本品質報告。
- **互動式頁面（`060`、`glm.pages`）** — `page_feedback` 資料表，以及隔離式 Node 24 搭配 Linux `seccomp` 的視覺化回答頁面轉譯。
- **Studio（`065`–`067`、`glm.studio`）** — `artifacts`、`studio_steps`、`studio_templates` 與 `studio_feed` 資料表支援附引用的表格、雙主持人語音導覽等 [Studio 成品](STUDIO.md)。抽取表格沿用既有的成品製作流程。
- **筆記編輯器（`070`、`glm.notes`）** — `note_attachments`（`BLOB`）、具冪等性的筆記建立鍵索引（`notes_create_key_idx`）、引用參照追蹤，以及 Milkdown（`@milkdown/crepe`、`@milkdown/kit`）搭配 CodeMirror 6 的編輯器整合。
- **筆記本封存（`090`–`092`、`100`、`glm.archive`）** — `archive_clock`（`ORA_ROWSCN` 閃回快照時鐘）、`archive_restore`（防崩潰的還原狀態標記）與 `archive_fence`（還原期間在所有程序關閉寫入的防護柵欄）。
- **維運與索引（`093`–`095`）** — `ops_worker` 心跳資料表、外鍵支援索引與[工作紀錄清理](JOB_RETENTION.md)所用的 `jobs_retention_idx`。遷移 095 只建立索引，每小時清理一次的排程須由管理者逐本啟用。
- **[讀取稽核](api/mcp.md#read-audit)（`101`–`102`）** — `read_audit` 記錄 MCP 與選用的[專案脈絡](api/ctx.md)介面所使用的身分、操作、結果和傳回的來源 ID。查詢與段落原文不會寫入。
- **共享代理憑證與跨筆記本搜尋（`glm.auth`、`glm.retrieve.federated`）** — 一次核發的密鑰（`standard` 為 64 字元的 URL-safe 權杖，或 `publisher` 為 `glmi_` 接上 64 字元權杖）可在單次呼叫中，於最多 64 本筆記本各自寫入一列獨立的 `access_tokens`，使用相同的 ULID `id` 與 SHA-256 `token_hash`（`POST /api/v1/agent-tokens`、`PUT /api/v1/agent-tokens/{id}/grants/{nb}`、`glm agent-token`）。不使用 schema 遷移、中央身分庫，也不做跨資料庫參照：憑證類別由該筆記本自己的資料列推得（`scopes == ["ingest"]` 且帶有 producer 者為 `publisher`，其餘為 `standard`），而 `scopes`、到期時間、撤銷、producer 命名空間與稽核列都嚴格留在各筆記本資料庫內（只有該筆記本的授權狀態實際改變時，才寫入 `token.grant` 與 `token.revoke` 稽核紀錄）。標準權杖要同時查核多本筆記本時，在該資料庫連線階段的准入查詢之後，每本最多做一次權杖 `SELECT`，最多同時四本，每本預設 3 秒、整次 30 秒。30 秒結束時還沒查核的筆記本視為未驗證。不快取憑證，因此撤銷在下一筆請求就生效；每個請求有一份有上限的使用對照，只對該請求實際用到的授權更新 `last_used_at`。跨筆記本搜尋（`POST /api/v1/search` 與全域 MCP 的 `search_notebooks`）讓 Bearer 驗證與各筆記本檢索共用同一個 30 秒的整份請求期限（最多同時四本、每本 10 秒；逾時、斷線或取消時，會取消尚未完成的工作並等候一段緩衝時間，時間內沒有停下的工作可能繼續執行），將要求的 `notebooks` 篩選與已驗證的 `read` 授權取交集，再以等順位倒數排名融合合併結果（`1 / (60 + local_rank)`，標明為跨筆記本未經校準；融合分數相同時先依 `-hit.score`、再依 `notebook` slug 決定先後），引用為 Unicode 碼點範圍的 `glm://{notebook}/passages/{source_id}/{version}/{start}-{end}`。

## 資料庫生命週期（`glm.db`）

- **引導建立（`glm db bootstrap`）**：以管理員使用者身分（本機為 `SYSTEM`，Autonomous Database 為 `ADMIN`）連線一次，在筆記本 schema 使用者尚不存在時建立該使用者、授予 `DB_DEVELOPER_ROLE` 與 `CTXAPP` 權限，並賦予其預設表空間的無限配額。
- **初始化（`glm db init`）**：套用尚未執行的 SQL 遷移，並在筆記本資料列不存在時建立它。若尚無嵌入設定集，使用 `oracle_onnx` 時會載入 `GLM_MULTILINGUAL_E5_SMALL`，再建立第一個啟用中的嵌入設定集。重複執行是安全的，不會變更現有項目。遷移工作階段會立即配置新資料表的儲存區段；初始化與模型安裝採用大量作業的呼叫時間上限，嵌入運算則有獨立的推論時間上限（見 `docs/DEVELOPMENT.md`）。
- **連線註冊表（`DatabaseRegistry`）**：載入 `databases.toml`（當檔案的 mtime 變更時自動重新載入）、於首次使用時延遲開啟連線池，並以短暫的 TTL 快取每本筆記本的就緒狀態。

### 遷移與還原的鎖定方式

遷移期間，一個輔助 Oracle 工作階段以 `FOR UPDATE NOWAIT` 鎖住
`schema_migration_steps` 的哨兵列。即使執行 DDL 的工作階段隱含提交交易，
第二個遷移仍會立即收到 `migration_running`。輔助工作階段設定儲存點後，
取得 `archive_fence` 的共用鎖，確認筆記本的世代未變且仍開放寫入。
服務中的交易可共用這個鎖。還原需要獨占鎖，等待逾時就會拒絕執行。

若 SQL 敘述含有 `archive_fence`（不分大小寫），輔助工作階段會回復至儲存點，
保留哨兵列的鎖。遷移工作階段會在執行敘述前及記錄步驟前取得防護鎖並檢查寫入權限。
若世代改變或已關閉寫入，交易會中止並回復 DML 變更。復原失敗的最後遷移時，
每次檢查都會取得獨占鎖，並核對同一筆還原標記與租約。Oracle 在執行 DDL 前會隱含
提交交易並釋放鎖，因此還原仍可能與 DDL 同時進行。第二次檢查失敗會停止遷移，
但無法復原已提交的 DDL。步驟提交後，輔助工作階段會重新取得防護鎖並再次檢查，
通過後才會繼續。執行 DDL 的工作階段會將 `DDL_LOCK_TIMEOUT` 設為 30 秒，
結束時重設為零。線上新增欄位時，等待既有交易的時間可能超過 Oracle 的 DDL
逾時限制，因此修改資料表前也會先以共用鎖等待既有寫入交易，最長 30 秒。
重試時會核對已記錄步驟的雜湊值並略過這些步驟。

## 工作佇列與排程器（`glm.jobs`）

- 工作排入佇列時使用 `dedupe_key`（針對排隊中與執行中工作的 `UNIQUE` 索引 `jobs_dedupe_uk`），使重複請求能具冪等性地合併。
- 背景工作程序以 `SELECT ... FOR UPDATE SKIP LOCKED` 認領工作，在處理器執行期間定期更新 `lease_until` 心跳，並於程序崩潰後回收已過期的租約。
- 失敗的工作會以指數退避（`2 ** attempts` 秒，上限為一小時）重試，最多嘗試 `max_attempts` 次，之後轉為 `state = 'failed'`。
- 工作處理器會從 `glm/jobs/handlers/*.py` 自動探索載入（`ingest`、`maintain`、`reembed`、`reprocess`、`learn`、`studio`、`channels`、`joplin`、`builtin`）。

## 模組接縫：建立來源

任何產生來源的入口（HTTP 上傳、Joplin 同步、通訊頻道訊息、自我更新監看、筆記編輯器）皆在單一短交易內依序執行相同的三個步驟：

1. 透過 `blobs.put(conn, data, media_type)` 儲存原始位元組（使用者輸入的文字會先存為 UTF-8 的 `text/markdown` 二進位物件）。
2. 建立或更新 `sources` 資料列，並將狀態設為 `status = 'pending'`。
3. 將 `source.ingest` 排入工作佇列，工作負載為 `{"source_id", "raw_sha256" | null, "media_type" | null, "reason": "create|update|refresh|reprocess"}`，且去重鍵設為 `dedupe_key = f"source.ingest:{source_id}:{raw_sha256 or 'fetch'}"`。

## 擴充接縫

- **API 路由器**：`server/src/glm/api/routers/*.py`，匯出 `router`（以及選用的 `prefix`，預設為 `/api/v1`）。
- **工作處理器**：`server/src/glm/jobs/handlers/*.py`，以 `@job_handler("kind")` 註冊。
- **CLI 命令群組**：`server/src/glm/cli/commands/*.py`，匯出 `app: typer.Typer`。

## Studio（`glm.studio`、`web/src/features/studio`）

- **十種成品類型，皆為 `provenance = 'derived'`**：包含 `briefing`、`study_guide`、`faq`、`timeline`、`mind_map`、`flashcards`、`quiz`、`comparison`、`custom`，以及 `audio_overview`（雙主持人 Podcast 對談）。`artifacts` 資料表強制執行 `CHECK (provenance = 'derived')`；將成品另存為筆記本筆記時，會寫入 `kind = 'note'` 且 `provenance = 'derived'` 的來源，使生成內容絕不會被當成原始證據檢索。
- **具步驟檢查點的背景生成（`studio.generate`）**：背景工作處理器會在短交易中將每個已完成的階段（證據挑選、模型呼叫、語音片段、最終音訊）以檢查點寫入 `studio_steps`（並將音訊二進位資料存入 `blobs`）。在 LLM 生成、TTS 語音合成或 `ffmpeg` 音量正規化期間皆不佔用資料庫工作階段；中斷或接續執行的工作會直接重用已完成的步驟。
- **引用驗證**：結構化 JSON 成品中的每項論述，以及 `audio_overview` 對談稿中的每一輪發言，都會與所選取的原始段落（`provenance = 'original'`）比對驗證，並解析至精確的 `(source_id, version, char_start, char_end)` 字元範圍。
- **語音導覽合成與 Podcast 訂閱源**：TTS 語音片段會透過 `ffmpeg`（`loudnorm`）正規化並串接為 32 kbps 單聲道 24 kHz 的 MP3（`audio/mpeg`），提供支援 HTTP 位元組範圍請求（`206 Partial Content`）的串流播放，以及選用的私有 Podcast RSS 2.0 訂閱源（`/api/v1/notebooks/{nb}/artifacts/feed.xml`），由儲存在 `studio_feed`（標記為 `glm:archive=credential`）中可撤銷的密鑰進行驗證。

## 視覺化回答頁面 Pages（`glm.pages`、`web/packages/page-renderer`、`web/src/features/pages`）

- **非來源的視覺化回答**：當回答更適合以比較表、流程圖、時間軸或權衡分析呈現時，`glm.pages` 會要求模型根據已驗證的引用與段落，撰寫受限的類 Markdown 頁面草稿（`##` 面板、14 種內建元件：`annot`、`api`、`ask`、`callout`、`chart`、`class`、`delta`、`er`、`flow`、`kv`、`sequence`、`state`、`timeline`、`tree`、視為不可信的 Temml MathML，以及 `[[alias]]` 引用標記）。草稿與別名對照表保存在既有助理訊息的 `messages.content` 與 `messages.metadata.page` 中（`060_pages.sql` 僅新增 `page_feedback`）；系統不會建立 `sources` 資料列，因此視覺化頁面絕不會被當成證據檢索。
- **白名單轉譯器與隔離式 Linux `seccomp`／Node 24 沙盒**：模型絕不直接撰寫可執行的 HTML 或腳本。`glm.pages.sandbox` 會先套用 Linux `seccomp`（`libseccomp.so.2`）過濾器以封鎖 socket 與網路系統呼叫，並設定 `RLIMIT_CPU=5s`、`RLIMIT_AS=2 GiB` 與 `RLIMIT_NOFILE=32` 資源上限後執行 Node 24（`--permission --allow-fs-read=<bundle> --jitless --disallow-code-generation-from-strings --max-old-space-size=96`），再由 `web/packages/page-renderer/index.js` 依據 `ALLOWED_ELEMENTS` 驗證轉譯出的 `<main>` 內容。
- **不透明來源（Opaque-origin）iframe**：`GET /api/v1/notebooks/{nb}/messages/{id}/page` 會提供獨立完整的 HTML 文件，於 `<iframe sandbox="allow-scripts">`（不含 `allow-same-origin`）內呈現，並套用嚴格的 CSP，僅允許固定 `bridge.js` 腳本的精確 SHA-256 雜湊值且禁止載入任何網路或外部資源。點擊引用或送出區塊回饋（`useful`／`wrong`／`followup`）時，會向父視窗傳送結構化訊息，由父視窗先比對所持有的訊息中繼資料驗證該筆引用，再開啟來源閱讀器或儲存回饋。

## 雲端筆記本生命週期（`glm.cloud`、`web/src/features/notebooks`）

- **每本雲端筆記本對應一座 OCI Autonomous AI Database**：`glm cloud create <slug> --profile <oci-profile>` 會佈建一座 Always Free 26ai 資料庫（`is_free_tier=True`、2 個 ECPU、20 GB 儲存空間、強制啟用 mTLS，並加上 `google-lm-slug=<slug>` 標籤）、將區域錢包下載至 `~/.config/google-lm/wallets/<slug>/`（權限 `0700`／`0600`）、將產生的密碼儲存於 `~/.config/google-lm/secrets/<slug>/`、依序以 `ADMIN` 身分執行 `lifecycle.bootstrap` 與以應用程式使用者身分執行 `lifecycle.initialize`，最後透過 `password_file`、`wallet_dir` 與 `wallet_password_file` 將筆記本登記至 `databases.toml`，使 `glm serve` 與 `glm worker` 啟動時無須互動式輸入密碼。
- **可續傳與檔案鎖保護**：中斷的 `glm cloud create` 在重試時，會在依代稱隔離的 `flock` 檔案鎖（`~/.config/google-lm/locks/<slug>.lock`）保護下，直接重用已加上標籤的資料庫與已儲存的密鑰。
- **具破壞性的刪除操作僅限 CLI**：`glm cloud delete <slug> --confirm-database-name <DB_NAME>` 必須同時驗證 `google-lm-slug` 標籤、完全相符的 OCI `db_name` 以及受託管的憑證路徑後，才會終止雲端資料庫並移除本機檔案。HTTP API（`glm.api.routers.cloud`）僅提供讀取與探索路由（`/api/v1/cloud/profiles`、`/api/v1/cloud/databases`）以及供網頁介面喚醒已停止雲端筆記本的 `POST /api/v1/notebooks/{nb}/cloud/start`。

## 筆記本封存檔（`glm.archive`、`web/src/features/archive`）

- **單一 `.glma` 檔案 = 一本完整筆記本**：`glm archive export`（以及 `GET /api/v1/notebooks/{nb}/archive`）會將所有使用者資料表、CLOB、BLOB 與向量資料表串流寫入單一可自我驗證的 `.glma` 封存檔（`GLMARC\x00\x01` 檔頭前導碼、deflate 壓縮紀錄、選用的通行密語加密——以 Argon2id 衍生金鑰並搭配 ChaCha20-Poly1305 之 STREAM 結構）：檔頭與檔尾資訊清單記錄各資料表列數與 SHA-256 校驗碼，且整個檔案本身亦具備獨立的校驗碼。
- **無長交易的一致性快照**：匯出時先在極小的交易中遞增 `archive_clock` 並讀取其 `ORA_ROWSCN`，接著透過多次短讀取呼叫以 `AS OF SCN :scn` 讀取所有資料表，期間筆記本仍可正常使用。
- **憑證安全與跨嵌入模型還原**：標記為 `glm:archive=credential` 的資料表或 JSON 鍵值（例如 `access_tokens` 與 `studio_feed`）在匯出時必須明確指定 `--encrypt`、`--without-credentials` 或 `--plain-credentials`，且在匯入時除非傳入 `--with-credentials`，否則一律略過。`glm archive import` 在更動目標資料庫前會先寫入 `archive_restore` 標記，依相依順序載入資料表，再檢查關鍵字搜尋與最近鄰向量搜尋。啟用驗證時，還會比對封存檔中的資料列數與雜湊摘要。系統會取消封存檔中尚未完成的向量重建工作。若目的端模型不相容或使用中的向量集缺少現行段落的向量，會排入一項 `notebook.reembed` 工作。套用本機較新的遷移後才會清除 `archive_restore`。

## 維運與單機部署（`glm.ops`、`deploy/`）

- **單一監管程序（`glm up`）**：在同一個程序樹中執行 FastAPI 伺服器與背景工作程序，具備有上限的指數退避自動重啟、`SIGTERM`／`SIGINT` 優雅排空停機（`GLM_SHUTDOWN_GRACE_SECONDS`），以及每本筆記本每分鐘最多更新一次的背景工作程序心跳（`ops_worker`，遷移 `093_operations.sql`）。
- **健康檢查與診斷（`glm doctor`、`/health`、`/api/v1/system/doctor`）**：`GET /health` 為不需驗證的程序存活檢查，絕不開啟資料庫工作階段；`glm doctor`（以及需擁有者驗證的 `/api/v1/system/doctor`）執行 `CHECK_REGISTRY`，檢查設定、模型、服務、資料庫連線與工作階段預算，以及工作佇列與背景工作程序。診斷每本筆記本最多使用一個連線，每次呼叫皆有時間上限。
- **安裝腳本與服務管理（`deploy/install.sh`、`glm service`）**：建置網頁應用程式、安裝鎖定版本的正式執行環境（`uv sync --locked`）、驗證主機前置需求（包含 Pages 所需的 Node 24 與 Linux `libseccomp.so.2`）、準備 `~/.config/google-lm`（權限 `0700`／`0600`），並安裝及管理用於 `glm up` 與定期排程 `glm archive backup --all` 的 systemd 單元（使用者或系統層級）。

標準安裝的每個資料庫連線預算：

| 程序 | 數量 | 每程序連線數 |
|---|---:|---:|
| API | 1 | 4 |
| 背景工作程序 | 1 | 4 |
| CLI doctor | 執行時 1 個 | 1 |
| 獨立通道程序 | 選用 | 2 |
| stdio MCP 或其他命令 | 每個同時執行的程序 | 2 |

包含 CLI doctor 的基本配置為 9 條連線。`GLM_POOL_MAX` 設定服務上限，
`GLM_CLIENT_POOL_MAX` 設定其他程序的上限。以 `GLM_SERVICE_PROCESSES`（預設 2）與
`GLM_CLIENT_PROCESSES`（預設 0，不含 doctor）設定預期的同時程序數。設定的上限總和
加一個診斷連線超過 `GLM_SESSION_LIMIT` 的 80%（預設 30 中的 24）時 doctor 發出警告。
此數值為估算，並非跨程序的強制預算；規劃時也要考慮其他應用程式與額外命令。

遷移期間，每個程序需為每組 DSN 與使用者另預留一個短期連線。此連線在 DDL 提交前後
持續持有遷移鎖，遇到涉及 `archive_fence` 的步驟時會暫時釋放還原防護鎖，詳見[遷移與還原的鎖定方式](#遷移與還原的鎖定方式)。
此連線使用獨立的連線池，讓請求連線池仍可回報還原未完成或遷移進行中。
上述基本配置不含這個連線。
