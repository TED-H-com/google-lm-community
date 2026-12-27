# 雲端筆記本資料庫

一本筆記本就是一個 Oracle Autonomous AI Database。`glm cloud create` 會完成建立資料庫、取得
wallet、登錄連線、建立應用程式帳號，以及初始化筆記本；預設也會上傳多語 ONNX 嵌入模型。
所有筆記本內容仍儲存在該資料庫，連線登錄檔只放連線資料與機密檔案的路徑。

## 準備

需要 Oracle Cloud 租戶、API 簽署金鑰，以及 `~/.oci/config` 中可用的 profile。OCI 使用者必須能
讀取租戶與區域資料、列出可存取的 compartment、查詢 `database/adb-free-count` 額度，並在目標
compartment 管理 Autonomous Database。請依組織政策授權，不要把金鑰放進專案。

安裝選用的 Python SDK：

```sh
cd server
uv sync --extra cloud
uv run glm cloud profiles
uv run glm cloud list --profile DEFAULT
```

套件安裝也可使用 `pip install 'google-lm[cloud]'`。本機資料庫功能不需要 OCI SDK；匯入 CLI、API
或 worker 不會載入 SDK。這裡使用 Python SDK，不需要 OCI 命令列工具。

若使用 `deploy/install.sh` 安裝主機服務，請從儲存庫根目錄執行
`GLM_UV_SYNC_ARGS='--extra cloud' ./deploy/install.sh`，讓獨立 release 包含 OCI SDK。
上述 `uv sync --extra cloud` 只設定原始碼環境，不會修改已安裝的 `~/.local/bin/glm`。
[Quickstart](../README.en.md) · [本機快速開始](../README.md)

## 開啟新筆記本

```sh
uv run glm cloud create research --profile DEFAULT --title '研究筆記'
uv run glm cloud create demo --profile DEFAULT --dry-run
```

slug 使用小寫英文字母開頭，最多 63 個字元，可含小寫字母、數字、`_`、`-`。資料庫名稱由租戶與
slug 產生：`GLM` + slug 的前 14 個英文字母／數字（大寫，略過 `_`、`-`）+ 租戶與 slug 雜湊的
前 8 碼（大寫），例如 `GLMRESEARCHNOTES3FA2B1C9`。建立前仍會檢查名稱衝突；相同租戶與 slug
會得到同一名稱。已存在的資料庫依標籤尋找，不改名，也不改既有連線別名。
`--compartment <OCID>` 選擇 compartment；預設為租戶根目錄。連線服務預設 `--service tp`，也接受
`low`、`medium`、`high`、`tpurgent`。測試可選 `--embedding fake`；實際檢索請用預設的 `oracle_onnx`。

命令逐步顯示進度與耗時。審查者於 2026-11-10 在 San Jose 實際執行完整生命週期，量到以下時間；
這是單次觀測，服務負載與網路會影響結果。第一次建立在 wallet 步驟遇到 HTTP gzip 解碼問題，修正後
重跑即完成；wallet 下載現在會先解碼 HTTP 內容，再檢查 zip 格式。

| 步驟 | 實測時間／結果 |
| --- | --- |
| 建立至 `AVAILABLE` | 59 秒 |
| 續跑建立：wallet／登錄／bootstrap | 1.5 秒／0.004 秒／1.3 秒 |
| 續跑建立：初始化（約 123 MB 模型上傳）／檢查 | 73 秒／0.7 秒；整次續跑共 1 分 19 秒 |
| `cloud status` | 6 秒 |
| `cloud stop` | 18 秒 |
| `cloud start` | 40 秒；2 秒後 `db check` 通過 |
| `cloud wallet` | 3 秒；之後可正常連線 |
| `cloud delete` 至 `TERMINATED` | 87 秒；wallet、機密與登錄項目已移除 |

從同一台美國東岸主機測量，每個 SQL statement 的來回延遲在 Ashburn 約 13 ms，在 San Jose
約 75 ms。應將應用程式伺服器部署在資料庫附近，並減少逐筆 SQL 往返。
`--dry-run` 只讀取雲端與登錄檔，顯示不含密碼的 SDK 請求，不寫檔也不建立資源。

失敗時會指出步驟；修正連線或權限問題後，**重跑同一條命令**。它會依 `google-lm-slug` 標籤尋找
已建立的資料庫、保留現有密碼、重用完整 wallet，並重跑可重入的 bootstrap/init。收到不確定的
建立回應時，會先查詢標籤，再使用同一組冪等 token 重試；OCI 的 token 有 24 小時有效期。
同一台主機同一 slug 的生命週期命令有檔案鎖，避免並行改寫機密。跨主機仍應由一個操作者執行。

機密存放位置：

```text
~/.config/google-lm/secrets/<slug>/admin_password
~/.config/google-lm/secrets/<slug>/app_password
~/.config/google-lm/secrets/<slug>/wallet_password
~/.config/google-lm/wallets/<slug>/tnsnames.ora
~/.config/google-lm/wallets/<slug>/ewallet.pem
```

目錄權限為 `0700`，檔案為 `0600`。三個密碼都會在建立請求之前原子寫入並同步至磁碟；wallet 只
保留 thin mode 所需的兩個檔案。不要刪除已存在資料庫的管理員／應用程式密碼；程式不會猜測或重設
它們。若完整 wallet 的密碼遺失，應還原密碼，或移除無法使用的 wallet 後重跑建立流程。
`glm cloud wallet <slug>` 可重新下載 managed wallet；若 wallet 密碼已遺失，這個明確的更新命令
可以產生新密碼並取得新 wallet。它不會呼叫 wallet 輪替 API。

登錄檔預設 `~/.config/google-lm/databases.toml`，使用 TOML 編輯保留其他項目與註解。若同一 slug
已登錄到別的連線，或標籤與登錄 OCID 不符，命令會拒絕覆寫。所有雲端資源變更都會重新確認
`google-lm-slug=<slug>`；未帶此標籤的資料庫可列出，但不會被啟動、停止、下載 wallet 或刪除。

## 容量、區域與生命週期

Always Free 每個租戶最多兩個 Autonomous Database，只能建立在 home region；每個 20 GB，最多
30 個資料庫 session，沒有備份還原。API 與 worker 的連線池上限是各行程分別計算，請合計預算。
本工具固定送出 26ai、OLTP、Always Free、ECPU、compute_count=2、20 GB、包含授權與 mTLS 的請求。
服務可能將 compute_count 回報為 1，這不代表建立失敗。

是否可建立 26ai Always Free，以 home region 的版本清單為準：只要服務回傳 26ai 且
`is_free_tier_enabled=true` 就符合資格，不再要求通過固定區域清單。審查者於 2026-11-10 在
San Jose 實際建立成功，證明原本排除該區域的清單不正確。

只有版本 API 無法查詢時，才使用 2026-11-10 的備援清單：Phoenix、Ashburn、San Jose、London、
Paris、Sydney、Mumbai、Singapore、Tokyo；`eligibility_source` 會明確顯示 `fallback` 與日期。
若服務明確回報不提供 26ai/free，不會用備援清單推翻它。查不到可用額度時拒絕建立新資料庫；
已存在的筆記本不會因沒有剩餘名額而無法續跑初始化。

```sh
uv run glm cloud status
uv run glm cloud status research
uv run glm cloud start research
uv run glm cloud stop research
uv run glm cloud wallet research
```

七天沒有活動可能自動停止，停止九十天可能被回收。`status` 顯示服務實際回報的停止／刪除日期與
維護時段；日期為 null 就是不曾回報排定時間，不自行推算期限。停止時間的 SDK 欄位叫
`time_reclamation_of_free_autonomous_database`，刪除時間則是
`time_deletion_of_free_autonomous_database`。停止原因無法只靠 `STOPPED` 判定，提示不會聲稱一定
是 Oracle 自動停止。這些欄位的定義見
[Oracle SDK AutonomousDatabase 文件](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/database/models/oci.database.models.AutonomousDatabase.html)。

Always Free 的雲端容量欄位可能是 null 或 0，不能當作使用量。已登錄且可連線的資料庫會透過
foundation 的 `stats` 查詢已配置的 schema segment 位元組；停止、未登錄或無法查詢時顯示未知，
不把未知寫成 0。`cloud list` 預設列出各 profile **home region 的根 compartment**；
`--all-compartments` 加上可存取的子 compartment，不會掃描其他區域的付費資料庫。

`glm db list` 與筆記本列表 API 同時啟動 SQL 探測與雲端提示。若雲端先回報 `STOPPED` 等非
`AVAILABLE` 狀態，會取消 SQL 連線嘗試，立即回傳 `state="unreachable"` 與 `cloud_state`、
`cloud_notice`；若 SQL 先成功，就不再等待雲端提示。SQL 先失敗時，會等到雲端提示完成或達到
自競速開始計算的 5 秒時限。SDK 未安裝、雲端很慢或權限不足時顯示 `UNKNOWN`。

雲端結果在行程內快取 `GLM_READINESS_TTL` 秒（預設 10 秒），不會每次 HTTP 列表都重新查詢。
`registry.invalidate(slug)`、連線設定變更與啟動／停止操作會使快取失效。健康 SQL 探測也會暫時
抑制重複的雲端提示查詢；需要完整資料時使用 `glm cloud status`。

## Keep-alive 與自動啟動

初始化會建立每日 03:00 UTC 的 `keepalive` 排程。持續運作的 worker 會連線輪詢與執行排程，這些
連線本身就會產生活動；worker 沒有運作時，keepalive 不會自己執行。已停止的資料庫也無法執行排程。

預設不會自動啟動。設定 `GLM_CLOUD_AUTOSTART=1` 後，worker 會記住本行程曾讀到的下一個工作／
排程時間；到期且資料庫停止時，先向提供者讀取目前是否為 Always Free。若不是，或讀不到答案，
就不啟動並寫下原因。時間與嘗試間隔只存在記憶體，不新增外部持久狀態。
**worker 重新啟動時無法讀取停止資料庫裡的排程**，所以此選項也允許啟動狀態未知的停止筆記本一次，
以讀取待辦工作，但仍只在提供者當時回報 Always Free 時才會啟動。使用 `glm cloud stop <slug>` 時，會在送出停止請求前將登錄檔的
`[databases.<slug>.cloud]` 寫入 `autostart = false`；即使停止請求失敗或 worker 重啟，也不會
自動啟動這本筆記本。`glm cloud start <slug>` 或 HTTP 啟動成功後才會移除這個欄位。

若提供者回報資料庫已非 Always Free，直接執行 `glm cloud start <slug>` 會顯示
`Database is not Always Free; pass --allow-paid or allow_paid=true to start it / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true`，並以結束碼 1 結束。
在網頁上按下「啟動」時，[啟動 API](api/cloud.md) 會回傳 HTTP 409，
`code` 為 `cloud_start_failed`，`detail` 是同一句提示，仍會遮蔽已知密碼。
網頁依 `type` 欄位的 `urn:google-lm:cloud:paid-start-refused` 顯示付費啟動指令。
確認願意付費後，擁有者可執行 `glm cloud start <slug> --allow-paid`，或呼叫
`POST /api/v1/notebooks/{nb}/cloud/start?allow_paid=true`。網頁與 worker 都不會自動加上這個選項。

`status` 與列表提示會顯示 `Stopped with glm cloud stop; run glm cloud start <slug>`。
若從 Oracle 主控台停止，程式不知道操作者的意圖，仍可能依自動啟動設定喚醒。

每個 worker 行程、每個 slug 預設至少隔 300 秒才會再嘗試，不論前一次成功或失敗；重啟行程會重設
這個記憶體間隔。建議使用單一 worker 管理雲端啟動。停用所有排程且已確認沒有工作時不會為它啟動。

## 刪除

```sh
uv run glm cloud delete research --confirm-database-name <完整資料庫名稱>
```

這是永久終止資料庫。名稱必須大小寫完全相符，且必須有相符的 slug 標籤。等待 `TERMINATED` 後才
移除本工具的 wallet、密碼與登錄項目。沒有刪除 API，也沒有背景程式會呼叫刪除。若雲端失敗會保留
本機資料，方便確認狀態並重試。若服務已不再回傳終止資源而回覆 404，命令會保留登錄資料，需操作者
確認雲端結果後手動清理；不把可能是權限錯誤的 404 當成刪除成功。

刪除完成後，`adb-free-count` 額度統計可能延遲數分鐘才更新。若立刻建立另一個資料庫而看到
「no free slot」，請稍候再用 `glm cloud profiles` 確認，不要把已完成的刪除誤判為失敗。

## 輸出範例

以下識別碼、名稱與時間均為示例，欄位形狀與 CLI 輸出相同。CLI 直接輸出 JSON 陣列；API 列表則以
`items` 與 `next_cursor` 包裝。

```text
$ glm cloud profiles
[
  {
    "profile": "research",
    "tenancy_id": "ocid1.tenancy.oc1..example",
    "tenancy_name": "Research Team",
    "home_region": "us-sanjose-1",
    "eligible_26ai": true,
    "eligibility_source": "service: list_autonomous_db_versions / is_free_tier_enabled",
    "free_used": 1,
    "free_available": 1,
    "error": null
  }
]

$ glm cloud status research-notes
[
  {
    "id": "ocid1.autonomousdatabase.oc1.sjc.example",
    "compartment_id": "ocid1.tenancy.oc1..example",
    "display_name": "google-lm-research-notes",
    "db_name": "GLMRESEARCHNOTES3FA2B1C9",
    "db_version": "26ai",
    "lifecycle_state": "STOPPED",
    "is_free_tier": true,
    "tags": {"google-lm-slug": "research-notes"},
    "etag": "example-revision",
    "stops_at": null,
    "deletes_at": null,
    "maintenance_begin": "2026-11-14T22:00:00Z",
    "maintenance_end": "2026-11-15T00:00:00Z",
    "profile": "research",
    "region": "us-sanjose-1",
    "registered_slug": "research-notes",
    "storage_used_bytes": null,
    "storage_error": "Database is not available; SQL storage statistics unavailable",
    "notices": ["Stopped with glm cloud stop; run glm cloud start research-notes"]
  }
]
```

## 手動連接現有資料庫

你可以從 OCI 主控台取得 wallet，把 `tnsnames.ora`、`ewallet.pem` 與各密碼放到上述私有目錄，
再自行加入連線。下面的路徑與 OCID 都是範例：

```toml
[databases.existing]
dsn = "mydb_tp"
user = "GLMAPP"
password_file = "~/.config/google-lm/secrets/existing/app_password"
wallet_dir = "~/.config/google-lm/wallets/existing"
wallet_password_file = "~/.config/google-lm/secrets/existing/wallet_password"
quota_gb = 20

[databases.existing.cloud]
profile = "DEFAULT"
region = "us-ashburn-1"
database_id = "ocid1.autonomousdatabase..."
compartment_id = "ocid1.compartment..."
```

`cloud` 子表是選用的，只提供生命週期查詢；不會替既有資料庫加標籤。沒有相符標籤仍會拒絕資源變更。
將管理員密碼安全地放入環境變數後，可用 foundation 的命令：

```sh
uv run glm db bootstrap existing --admin-user ADMIN --admin-password-env GLM_ADMIN_PASSWORD
uv run glm db init existing --title '既有筆記本' --embedding oracle_onnx
uv run glm db check existing
```

## 設定與故障處理

| 環境變數 | 預設值／用途 |
| --- | --- |
| `GLM_DATABASES_FILE` | foundation 的登錄檔路徑；可用 scratch 檔驗證 |
| `GLM_OCI_CONFIG_FILE` | `~/.oci/config` |
| `GLM_CLOUD_CONFIG_DIR` | `~/.config/google-lm`；測試可換成暫存的私有目錄 |
| `GLM_CLOUD_READ_ONLY` | `0`；設為 `1` 拒絕 OCI 資源變更與 wallet 下載，仍可對已存在連線執行 SQL 初始化 |
| `GLM_CLOUD_AUTOSTART` | `0` |
| `GLM_CLOUD_AUTOSTART_INTERVAL` | `300` 秒，每行程的失敗／成功嘗試間隔 |
| `GLM_CLOUD_HTTP_TIMEOUT` | `10` 秒，SDK 連線與讀取時限各自計算 |
| `GLM_CLOUD_WAIT_TIMEOUT` | `900` 秒，生命週期等待或初始化的總時限 |
| `GLM_CLOUD_POLL_SECONDS` | `5` 秒，生命週期輪詢間隔 |
| `GLM_CLOUD_HINT_TIMEOUT` | `5` 秒，自列表競速開始計算的雲端提示時限 |
| `GLM_ONNX_MODEL_PATH` | 可直接使用已驗證的 ONNX 模型，避免重新下載 |

OCI 維護、網路或權限問題都可能讓呼叫失敗。查詢雲端帳戶、列出資料庫或啟動資料庫時，
若提供者回報錯誤，HTTP API 的固定提示為
`Cloud operation failed; check the server log. / 雲端作業失敗，請查看伺服器日誌。`。
請在伺服器日誌查看提供者的錯誤細節。CLI 與日誌中的服務例外診斷資訊包括 HTTP 狀態、服務錯誤碼（如
`LimitExceeded`、`NotAuthorizedOrNotFound`、`IncorrectState`）、訊息與 `opc-request-id`，可供
調查或詢問支援。其他例外顯示類別與訊息的第一行。錯誤細節會先將該 slug 三個已儲存密碼的所有
出現位置換成 `***`，再限制為 300 個字元；不列印 SDK 請求，也停用可能記錄密碼的 HTTP tracing。
先確認 profile、IAM、連線與服務狀態，再重跑命令。若是在初始化失敗，可用 `glm db check`
診斷；foundation 的 Oracle DDL 與 migration 記錄無法跨主機當機做到完全原子化，極窄的 DDL 完成、
記錄尚未寫入時段仍需操作者檢查字典與 migration journal。

測試：`make check` 使用本機真實 Oracle 與雲端狀態假物件，排除 `live`。明確執行唯讀雲端檢查：
`./dev/test.sh tests/cloud/test_live.py -m live`。請指定 `GLM_TEST_CLOUD_SLUG` 為自己已建立的測試筆記本識別碼，選用的 `GLM_TEST_CLOUD_PROFILE` 預設為 `DEFAULT`。
