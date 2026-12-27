# `google-lm` 安裝與維運指南

[Quickstart](../README.en.md) · [本機快速開始](../README.md)

本指南說明如何在 Linux 主機上安裝 `google-lm`、連接 Oracle AI Database（Always Free Autonomous AI Database 或本機 Oracle AI Database Free）、設定對話模型、以 `systemd` 服務常駐執行並啟用每日 `.glma` 封存備份、設定 HTTPS 反向代理、無損升級版本，以及使用 `glm doctor` 進行問題診斷。

英文版請參考 [`docs/INSTALL.md`](./INSTALL.md)。

---

## 1. 首次設定

開始前先選擇資料庫。使用 Autonomous Always Free 時，請先確認 [OCI 帳戶與 CLI 的先決條件（英文）](CLOUD.md)；使用本機 Oracle Free 時，請先備妥 Docker。測試首次引用回答前，請先依[模型設定](#3-模型設定)準備可用的對話模型。安裝器會準備正式版與設定範本，但不會建立筆記本或啟動服務。

```bash
# 1. 安裝套件：複製儲存庫並執行安裝腳本（檢查 uv、Node >= 24、libseccomp、pnpm、git；建置前端介面；安裝 ~/.local/bin/glm）
git clone https://github.com/TED-H-com/google-lm-community.git google-lm
cd google-lm
GLM_UV_SYNC_ARGS='--extra cloud' ./deploy/install.sh
export PATH="$HOME/.local/bin:$PATH"

# 2. 準備筆記本與模型：在 2A、2B 中擇一，然後設定對話模型。
# 2A. 選項 A — Oracle Autonomous AI Database Always Free（推薦作為雲端持久儲存）
glm cloud create research --profile DEFAULT --title "研究工作區"

# 2B. 選項 B — 本機 Oracle AI Database Free 容器（適用於本機或開發環境）
export GLM_ORACLE_PORT=15210
export GLM_ORACLE_PASSWORD="<container-system-password>"
export GLM_DB_RESEARCH_PASSWORD="<choose-app-password>"
printf 'GLM_ORACLE_PORT=%s\nGLM_ORACLE_PASSWORD="%s"\n' "$GLM_ORACLE_PORT" "$GLM_ORACLE_PASSWORD" > "$HOME/.config/google-lm/dev.env"
chmod 600 "$HOME/.config/google-lm/dev.env"
make dev-db
cat >> "$HOME/.config/google-lm/databases.toml" <<TOML
[databases.research]
dsn = "127.0.0.1:${GLM_ORACLE_PORT}/FREEPDB1"
user = "GLM_RESEARCH"
password_env = "GLM_DB_RESEARCH_PASSWORD"
quota_gb = 20
TOML
printf 'GLM_DB_RESEARCH_PASSWORD="%s"\n' "$GLM_DB_RESEARCH_PASSWORD" >> "$HOME/.config/google-lm/service.env"
glm db bootstrap research --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD
glm db init research --title "研究工作區"

# 3. 安裝並啟動 systemd 使用者服務與每日備份（或以 `glm up` 在前景執行）
glm service install --backup-dir "$HOME/.local/share/google-lm/backups" --backup-keep 7

# 4. 檢查已安裝的正式版、資料庫、背景工作程序與 API。
glm doctor --language zh-Hant
# 設定好對話模型且獲准呼叫真實模型後，可加上 --models。

# 5. 在瀏覽器開啟工作區
# 從 ~/.config/google-lm/service.env 讀取擁有者權杖（GLM_OWNER_TOKEN），開啟 http://127.0.0.1:8000
```

設定完成後，請用[範例問題](../README.md)試問一次，打開引用確認原文相符。

快速開始將選用的 OCI SDK 納入已安裝 release。僅使用本機時可省略
`GLM_UV_SYNC_ARGS='--extra cloud'`。只在 `server/` 執行 `uv sync --extra cloud`，
不會把 SDK 加入獨立安裝的 `~/.local/bin/glm` release。

安裝器會在新建的私有 `service.env` 中產生獨立的隨機 `GLM_SESSION_SECRET`。
`glm service install` 和 `glm service refresh` 都以最後一筆設定為準，移除先前的重複設定。
若缺少密鑰或最後一筆的值為空，會先採用行程環境中的密鑰，若仍無值則產生新密鑰。
舊版 `service.env` 缺少密鑰或密鑰為空時，升級會自動補上，即使沒有受管理的單元也一樣。
若產生了新密鑰，請在重啟後重新登入。往後重新啟動或使用
多個 API 行程都會共用已儲存的密鑰。變更密鑰或擁有者權杖會使既有工作階段失效。
未設定密鑰時，每個行程會使用各自的暫時密鑰。`glm doctor` 會回報其環境中的設定狀態。

若只想檢查系統環境是否具備必要工具（不寫入任何檔案）：

```bash
./deploy/install.sh --check
```

頁面回答由伺服器轉譯。請安裝 Node 24 LTS 以上版本，並將其 `bin` 目錄加入服務的 `PATH`。Debian/Ubuntu 請安裝 `libseccomp2`（`sudo apt install libseccomp2`），Fedora 請安裝 `libseccomp`（`sudo dnf install libseccomp`）。`glm doctor` 使用與頁面狀態 API 相同的隔離轉譯器探測。

---

## 2. 資料庫選項

每本筆記本皆對應一個獨立的 Oracle 結構描述（`一筆記本 = 一資料庫`）。您可以任選其一，或在 `~/.config/google-lm/databases.toml` 中同時設定兩種資料庫，並透過 `glm archive` 在兩者之間搬移筆記本。

| 選項 | 適用情境 | 容量與限制 | 設定指南 |
| :--- | :--- | :--- | :--- |
| **Oracle Cloud Always Free Autonomous AI Database (26ai)** | 長期個人或團隊研究工作區、不佔用主機磁碟空間、具備託管 mTLS 安全連線 | 每個 OCI 租戶可建立 2 座 Always Free 資料庫、每座 20 GB 儲存空間、上限 30 個同時連線工作階段 | [`docs/CLOUD.md`](./CLOUD.md)（`glm cloud create <slug> --profile <profile> --title "<title>"`） |
| **本機 Oracle AI Database Free 容器（`dev/oracle-up.sh`）** | 離線工作站、本機測試，或具備 >= 4 GB 記憶體與 Docker 的主機 | 每個可插拔資料庫（`FREEPDB1`）最高 12 GB 使用者資料，本機 TCP 連線 | `make dev-db` + `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD` + `glm db init <slug> --title "<title>"` |

### `~/.config/google-lm/databases.toml`（權限 `0600`）範例

格式錯誤或只寫入一部分的 `databases.toml` 可能使 `glm serve` 無法啟動。更新時請先完整寫入
暫存檔，再以原子方式取代設定檔；若啟動失敗，請修正 TOML 與必要欄位後重新啟動。

```toml
# 雲端筆記本（由 `glm cloud create` 下載 mTLS PEM 錢包）
[databases.urban]
dsn = "urban_tp"
user = "GLM_URBAN"
password_env = "GLM_DB_URBAN_PASSWORD"
wallet_dir = "~/.config/google-lm/wallets/urban"
wallet_password_env = "GLM_DB_URBAN_WALLET_PASSWORD"
quota_gb = 20

# 本機 Oracle Free 容器筆記本
[databases.local_notes]
dsn = "127.0.0.1:15210/FREEPDB1"
user = "GLM_LOCAL_NOTES"
password_env = "GLM_DB_LOCAL_NOTES_PASSWORD"
quota_gb = 20
```

請將參照的密碼環境變數（如 `GLM_DB_URBAN_PASSWORD`）寫入 `~/.config/google-lm/service.env`（權限 `0600`）。連線池從零開始；API 與背景工作程序使用 `GLM_POOL_MAX`（預設 `4`），其他程序使用 `GLM_CLIENT_POOL_MAX`（預設 `2`），兩者上限皆為 `10`。規劃時須將所有程序計入 Always Free 資料庫的 30 連線上限。

DSN 與資料庫使用者相同的設定共用連線池。連線設定或密碼檔案變更後，舊連線池會停止借出連線，並須等舊連線全部關閉後才會開啟新連線。`GLM_POOL_RETIRE_GRACE_SECONDS` 預設為 30 秒，決定借出的連線在遭中斷前可繼續使用多久。首次連線的資料庫在確認筆記本 ID 之前，可能須等待其他已滿的連線池騰出空間；閒置連線可先行關閉以騰出空間。管理員初始化連線也受此上限限制，可能須等待其他連線關閉。不同連線設定指向相同筆記本 ID 時，筆記本清單會在後面的項目標示 `duplicate_of`，`glm doctor` 也會回報重複設定。當資料庫因憑證問題拒絕登入（例如 `ORA-01017` 或帳號已鎖定 `ORA-28000`）時，註冊表會在記憶體中記住該次拒絕，並在十五分鐘後或該項目的設定與憑證內容變更後才再次嘗試登入，以免重複探測與請求拖慢連線或導致資料庫帳號被鎖定。

---

## 3. 模型設定

`google-lm` 支援兩類模型家族。預設情況下，`./deploy/install.sh` 會建立 `~/.config/google-lm/models.toml.example`，並保持 `models.toml` 不存在以啟用自動偵測：

1. **CLI 訂閱工具（`provider = "cli"`）**：使用本機已登入的 `claude`（Claude Code）、`codex`（OpenAI Codex CLI）、`agy`（Antigravity CLI）或 `grok`。當 `models.toml` 不存在時，`google-lm` 會自動偵測 `PATH` 上已登入的 CLI 工具。
2. **API 金鑰供應商（`provider = "anthropic"` 或 `provider = "openai_compat"`）**：透過 `api_key_env` 指定的環境變數名稱連接 Anthropic、OpenAI、Google Gemini、xAI、OpenRouter，或本機 Ollama / vLLM 伺服器（請勿將金鑰明文直接寫進 `models.toml`）。若需指定明確的模型設定檔，請將 `models.toml.example` 複製為 `models.toml`（`chmod 600 ~/.config/google-lm/models.toml`）。

```toml
[profiles.claude]
provider = "cli"
runner = "claude"
model = "claude-opus-5-5"
effort = "low"

[profiles.openai]
provider = "openai_compat"
model = "gpt-6.1"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[profiles.local_ollama]
provider = "openai_compat"
model = "qwen3:8b"
base_url = "http://127.0.0.1:11434/v1"

[defaults]
chat = "claude"
fast = "claude"
```

### 設定對話輸入上限

模型設定檔可指定 `max_input_tokens`。依照[回答模型的估算方式](api/answers.md)，光是固定對話指令就需要約 **1114** 個 token。系統接受的最低設定值為 1024，使用此值會使每次附引文的回答都失敗。請為問題、對話紀錄、來源段落及 CLI 格式保留額外空間。若上限低於固定指令的估算用量，`glm doctor` 會提出警告。

### 讓對話模型在本機執行

對話中的模型選單只會切換撰寫回答的模型。搜尋規劃與對話標題可能由另一個「快速模型」處理。即使回答由本機模型撰寫，遠端快速模型在規劃搜尋時仍可能收到問題及近期對話，或在產生標題時收到回答的部分文字。

若要讓這些對話模型呼叫留在本機，請在 `models.toml` 中只設定本機端點，並將兩個預設值都設為本機模型。若使用上方的本機模型設定檔，請改成：

```toml
[defaults]
chat = "local_ollama"
fast = "local_ollama"
```

在每本筆記本（包含既有筆記本）的「設定 → 預設模型」中，確認「對話模型」與「快速模型」都選用本機模型。筆記本已儲存的選擇優先於全域預設值。對話中的回答模型也要維持本機設定。這只涵蓋對話模型呼叫，不代表其他功能都能離線運作。

### 在 `systemd` 下執行 CLI 模型的注意事項

CLI 訂閱工具（`claude`、`codex`、`agy`、`grok`）會從 `$HOME` 讀取憑證（例如 `~/.claude/`、`~/.codex/`、`~/.config/`），且執行檔通常位於使用者執行檔目錄（`~/.local/bin`、`~/.npm-global/bin`、`/usr/local/bin`）。`glm service install` 產生的單元檔會保留 `$HOME` 與 `PATH`，並設定 `ProtectHome=no`，讓 CLI 工具在服務沙箱內可更新 OAuth 權杖。

執行以下指令以實際測試請求驗證已設定或自動偵測的模型是否正常回應：

```bash
glm doctor --models
```

---

## 4. 以常駐服務執行（`glm up` 與 `glm service`）

### 前景程序監管器（`glm up`）

`glm up` 會在同一個受監管的程序樹中同時執行 FastAPI HTTP 伺服器（`glm serve`）與背景工作程序（`glm worker`）：
- 當任一子程序意外結束時，以指數退避（`1s` → `2s` → `4s` → … → `30s`，穩定運作滿 `60s` 後重設）自動重啟，並在連續 5 次快速失敗後以非零狀態碼結束。
- 轉發 `SIGINT`/`SIGTERM` 給兩個程序群組，並等待最多 `GLM_SHUTDOWN_GRACE_SECONDS`（預設 20 秒）讓進行中的回答與執行中工作正常完成。

### `systemd` 服務管理（`glm service`）

```bash
# 預覽單元檔與建議的環境值（機密已遮蔽；不寫入檔案）
glm service install --print --backup-dir "$HOME/.local/share/google-lm/backups"

# 安裝並啟動使用者服務（~/.config/systemd/user/google-lm.service）
glm service install \
  --host 127.0.0.1 \
  --port 8000 \
  --public-url https://notebooks.example.com \
  --backup-dir "$HOME/.local/share/google-lm/backups" \
  --backup-keep 7

# 啟用 lingering，讓使用者服務在主機開機時無須互動式登入即可啟動
sudo loginctl enable-linger "$USER"
```

`glm` 啟動時會自行從 `GLM_CONFIG_DIR` 讀取 `service.env`（單元檔僅設定 `GLM_CONFIG_DIR`，不使用 `EnvironmentFile=`）。既有 `service.env` 的值會保留，即使 install 旗標指定不同值也不覆寫。預覽顯示實際合併後的
環境設定並遮蔽機密；預覽與安裝都會列出被既有值覆蓋的各個旗標。要變更 host／port／public URL，
請編輯該私有檔案。備份單元的命令列選項維持原有優先順序，並顯示於產生的單元內容中。`glm up` 不接受
host／port 旗標：請在 `service.env` 或行程環境設定 `GLM_HOST`／`GLM_PORT`。
不得把 `service.env` 當 shell 腳本載入。

若偏好安裝為系統層級單元 `/etc/systemd/system/google-lm.service`（仍透過 `SUDO_USER` 以呼叫端的非 root 使用者帳號執行，絕不以 `root` 身分執行），請加上 `--system`：

```bash
sudo env PATH="$PATH" glm service install --system --backup-dir /var/backups/google-lm
```

注意：`--system` 單元檔的產生與路徑權限解析已透過 `systemd-analyze verify` 驗證；測試套件中的端對端實際服務啟動測試則以 `--user` 模式執行。

若偏好以獨立的 `google-lm-api.service` 與 `google-lm-worker.service` 單元取代 `glm up`，請加上 `--split`（若要在既有安裝上切換單一單元與 `--split` 模式，請先執行 `glm service uninstall`）。

日常服務指令：

```bash
glm service status          # 對所屬單元執行 systemctl status
glm service logs -f         # 追蹤服務與備份單元的 journalctl 紀錄
glm service refresh         # 原地重新產生所屬單元檔，有變更時執行 daemon-reload
glm service restart         # 重新啟動執行中的服務
glm service stop            # 停止執行中的服務
glm service uninstall       # 停用並移除單元檔（保留 ~/.config/google-lm、錢包、備份與資料庫）
```

`glm service refresh` 會原地重新產生所屬單元檔（保留單一或 `--split` 模式以及 `service.env` 設定的備份計時器），僅重寫內容有變更的檔案並於必要時執行 `daemon-reload`，不會重啟服務。更新時會加鎖，確保既有的 `service.env` 只保留一筆非空的 `GLM_SESSION_SECRET`，其餘各行保持原樣。需要變更時會以原子方式替換檔案，權限設為 `0600`，遇到符號連結則拒絕寫入。若先前版本安裝的 journal 曾出現 `EnvironmentFile= path is not absolute, ignoring: "/…/service.env"`，由於 `glm` 本來就會自行讀取 `service.env`，該訊息在舊版即不影響運作，執行 `glm service refresh`（或 `glm service upgrade`）更新單元檔後便不再出現。

首次安裝或執行 `glm service refresh --reset-path` 時，服務帳號的 `~/.local/bin` 和
`~/.npm-global/bin` 會排在呼叫端的 `PATH` 前面，完全相同的目錄只保留第一次出現的位置。
每一項都必須是非空的絕對路徑。未設定 `PATH` 時，預設使用 `/usr/local/bin:/usr/bin:/bin`。
若值為空字串、結尾有冒號，或包含 `.` 或未展開的 `~/bin`，程式會在寫入單元檔前停止。

診斷、重新安裝與一般的 `refresh`（含升級）都會沿用受管理服務（含備份）已安裝的完整 `PATH`，
並保留有效路徑中重複的目錄。計時器沒有 `PATH`。若所有單元的路徑都被一致地修改，診斷工具無法偵測。
只要仍可辨識安裝模式，`refresh` 就能從其他單元補回缺少的設定行或單元檔。
若所有路徑設定都遺失，則使用服務帳號的上述兩個目錄，再接上預設路徑。

若 PATH 設定行互相衝突、重複或格式錯誤，必須明確修復。請先確認目前 shell 的工具位置及所有目錄都可信。
使用者服務請執行 `glm service refresh --reset-path`。系統服務須注意 sudo 可能改用自己的
`secure_path`。若要沿用已檢查的 shell 路徑，請以服務帳號執行
`sudo env PATH="$PATH" glm service refresh --system --reset-path`。
若原先有指定名稱，請加上 `--name NAME`。重新啟動服務後，變更才會生效。

從舊版升級時，請使用此版本原始碼中的 `deploy/upgrade.sh`，以便在暫停備份或遷移資料庫前檢查
已安裝的 PATH。若設定不安全或有歧義，程式會停止升級，保留目前版本。若已安裝的 CLI 尚無
`--reset-path` 選項，請先備份受管理的單元檔，再逐一修正各服務的 `Environment="PATH=…"`
設定行。請保留預期的目錄順序，讓所有服務使用同一組已確認的絕對路徑，計時器不需修改。
執行 `systemctl --user daemon-reload`（系統服務使用 `sudo systemctl daemon-reload`）後再試一次。
舊版升級腳本可能已遷移資料庫，才在更新單元時發現路徑無效。自動回復程式碼時，已套用的增量遷移仍會保留。

指定 `--backup-dir DIR` 時，`glm service install` 也會啟用 `google-lm-backup.timer`（`OnCalendar=*-*-* 03:30:00`、`RandomizedDelaySec=15m`、`Persistent=yes`），每日執行 `glm archive backup --all --dir DIR --keep N` 並清理較舊的 `<slug>-<UTC timestamp>.glma` 封存檔。預設未設定通行密語檔案時，`glm archive backup` 會寫入**不含憑證**的未加密 `.glma` 封存檔（還原後須重新核發權杖並重新輸入頻道與訂閱源密鑰）。若要在備份中包含加密憑證資料，請建立權限為 `0600` 的通行密語檔案，在 `~/.config/google-lm/service.env` 中將 `GLM_ARCHIVE_PASSPHRASE_FILE` 設為該檔案路徑，並務必將通行密語另外保存在此主機以外的位置——沒有該密語將無法讀取加密備份。安裝程式絕不會自動產生通行密語。

---

## 5. 設定 HTTPS 反向代理（`deploy/proxy/`）

`google-lm` 預設綁定 `127.0.0.1:8000`。**Caddy**、**nginx** 與 **Cloudflare Tunnel** 的設定檔位於 [`deploy/proxy/`](../deploy/proxy/README.md)：

- **Caddy**（[`deploy/proxy/Caddyfile`](../deploy/proxy/Caddyfile)）：自動 HTTPS、`flush_interval -1` 無緩衝 SSE 串流、`request_body { max_size 100MB }`、支援長時間 CLI 模型回答的 `600s` 讀寫逾時，以及 `/dav/<notebook>` 的完整 WebDAV 方法轉發。
- **nginx**（[`deploy/proxy/nginx.conf`](../deploy/proxy/nginx.conf)）：TLS 1.2/1.3、`proxy_http_version 1.1`、`proxy_buffering off`、`proxy_request_buffering off`、`chunked_transfer_encoding on`、`proxy_read_timeout 600s` 及 `client_max_body_size 100m`。
- **Cloudflare Tunnel**（[`deploy/proxy/cloudflared.yml`](../deploy/proxy/cloudflared.yml)）：連接 `http://127.0.0.1:8000` 原點伺服器（`connectTimeout: 30s`、`noHappyEyeballs: true`）。SSE 串流與 Joplin WebDAV 所需的 Cloudflare 主控台快取與 WAF 規則請見 [`deploy/proxy/README.md`](../deploy/proxy/README.md)。

執行 `glm service install --public-url https://notebooks.example.com` 時，若尚未設定 `GLM_TRUSTED_PROXIES`，系統會自動在 `~/.config/google-lm/service.env` 中寫入 `GLM_TRUSTED_PROXIES="127.0.0.1"` 並印出提示：

```ini
GLM_PUBLIC_URL="https://notebooks.example.com"
GLM_TRUSTED_PROXIES="127.0.0.1"
```

- `GLM_PUBLIC_URL` 設定顯示於「設定 → **連線**」中的外部基礎網址，供 MCP 用戶端（Claude Code、Claude Desktop、Cursor、Codex）、OpenAI 相容用戶端與 Joplin WebDAV 同步使用（`docs/CONNECT.md`）。
- `GLM_TRUSTED_PROXIES` 限制哪些連線來源可提供 `X-Forwarded-For`、`X-Forwarded-Proto` 與 `X-Forwarded-Host`。瀏覽器 Cookie 工作階段需要來自受信任反向代理的 `X-Forwarded-Proto: https`，使 `Origin` CSRF 檢查與 `https://` 公開網址一致。若您的反向代理執行於另一台主機或容器橋接網路而非 `127.0.0.1`，請將 `GLM_TRUSTED_PROXIES` 中的 `127.0.0.1` 改為該反向代理主機的 IP 位址或 CIDR 網段。

---

## 6. 版本升級、備份還原與主機搬移

### 版本升級（`deploy/upgrade.sh`）

```bash
./deploy/upgrade.sh
# 或透過 CLI 執行（可選擇性傳入 Git ref 或 --no-fetch）：
glm service upgrade
```

若安裝時指定了服務名稱，請沿用相同的 `--name` 選項。系統層級的單元請用
`sudo env PATH="$PATH" ./deploy/upgrade.sh --system` 升級，並沿用原服務名稱。

升級程式會先查詢所有受管理單元的 systemd 狀態，再停止單元或遷移資料庫。若無法連線至使用者匯流排，請以服務帳號登入後執行，或將 `XDG_RUNTIME_DIR` 設為該帳號的執行階段目錄。啟動中、重新載入中或停止中的單元都視為執行中。

升級程序分為四步。

1. 在服務持續運作期間，解析目標 Git 版本並於 `~/.local/share/google-lm/releases/` 下建立全新的虛擬環境與正式版 `web_dist` 建置。
2. 暫停執行中的所屬備份單元，並在舊版 API 與背景工作程序持續執行時執行 `glm db migrate --all`。新增式遷移保持與舊版相容。無法連線的筆記本會逐一列出並略過，恢復連線後以 `glm db migrate <slug>` 完成。若可連線的資料庫遷移失敗，維持舊版並恢復備份單元。
3. 停止執行中的 API 與背景工作單元，分別以原子替換方式更新 `current` 與 `venv` 連結，執行 `glm service refresh` 後重新啟動這些單元。合併服務或 API 單元須通過 `/api/v1/health` 檢查。每次啟動 API 時，升級程式預設最多等候 90 秒，復原舊版時也一樣。可將 `GLM_UPGRADE_HEALTH_SECONDS` 設為 1 到 900 之間的整數來調整等候秒數。獨立的背景工作單元須持續執行，並在接下來每隔一秒的兩次檢查中維持相同的 systemd `InvocationID`。若只重啟背景工作單元，會略過 HTTP 檢查。這項檢查只確認行程仍在執行。若啟用失敗，程式會恢復兩個連結，逐位元組還原原有單元檔，執行 `daemon-reload`，再嘗試重啟舊版單元並做相同檢查。若復原失敗，會明確回報。
4. 恢復原先執行中的備份單元，清理暫存目錄與較舊版本，保留目前與前一版本，最後執行 `glm doctor`。診斷失敗會列在需要處理的項目下，不會將成功的升級判為失敗。

升級的結束代碼 **0** 表示安裝及所有適用的重啟檢查均成功，即使 `glm doctor` 回報失敗也一樣。**1** 表示升級或復原失敗，包括無法讀取單元狀態。**2** 表示引數、版本或 `GLM_UPGRADE_HEALTH_SECONDS` 的值無效。**75** 表示另一個升級程序已鎖定此安裝目錄，請等它結束後再試。若 Git 抓取失敗，或鎖定因其他原因失敗，程式可能傳回該指令的結束代碼。

若原先沒有執行中的受管理服務，升級只會切換連結。請自行重啟手動啟動的 API、
背景工作程序及其他行程，再檢查執行中的版本。

#### 回到前一版程式

使用升級時顯示的前一版目錄。以下採用預設安裝位置與服務名稱，請替換範例中的版本目錄。

```bash
root="$HOME/.local/share/google-lm"
old="$root/releases/release-OLD"
ln -sfn "$old" "$root/current" && ln -sfn "$old" "$root/venv"
"$root/current/bin/glm" service restart
```

若使用受管理的單元，請依升級程式列出的指令重啟。指令會帶入安裝時的 `--name`，系統層級的單元還會加上 `sudo` 和 `--system`。手動啟動的行程請自行重啟。
資料庫保留新版的新增式遷移。前一版可讀取來源、回答問題及匯入新資料，但 `doctor`
會回報未知遷移（結束代碼 1）。舊版的封存檔匯入與網頁還原會因新版遷移紀錄而拒絕執行
（`needs_migration`，CLI 結束代碼 4）。請保留完整的遷移紀錄。

**回到前一版後若要用備份覆寫資料**，請先停止寫入行程，並使用認得所有已套用遷移的匯入程式。
即使兩個連結均指向舊版，也請使用升級時顯示的 `releases/` 下新版執行檔的絕對路徑。
若自動復原已移除新版，請先重新升級。詳見[還原指令](BACKUP.zh-TW.md#回到前一版程式後還原備份)。
下方一般的 `glm` 範例假設目前選取的版本認得目標資料庫的結構。

隨時檢查目前執行的建置版本資訊：

```bash
glm version --json
curl -s http://127.0.0.1:8000/api/v1/health
```

### 備份、還原與跨環境搬移

Doctor 會在期限內驗證封存檔；備份檢查與還原演練請見 [BACKUP](BACKUP.md#scheduled-backups-and-restore-drill)。

```bash
# 將所有筆記本（或單一筆記本）備份為獨立可攜的 .glma 封存檔
glm archive backup --all --dir "$HOME/.local/share/google-lm/backups" --keep 7
glm archive verify "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma"

# 還原至已建立的空白筆記本資料庫（例如新建雲端筆記本後）
glm cloud create urban_cloud --profile DEFAULT --title "都市研究"
glm archive import "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma" --into urban_cloud --with-credentials

# 覆蓋還原至現有損毀的筆記本資料庫
glm archive import "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma" --into urban --replace --yes-replace urban --with-credentials
```

當未設定 `GLM_ARCHIVE_PASSPHRASE_FILE` 時，`glm archive backup` 會寫入不含憑證的未加密封存檔（匯入後須重新核發權杖並重新輸入頻道與訂閱源密鑰）。若要包含憑證，請將 `GLM_ARCHIVE_PASSPHRASE_FILE` 指向權限為 `0600` 的通行密語檔案，將密語副本保存在本機以外的位置（沒有密語無法開啟加密備份），並在執行 `glm archive import` 時加上 `--with-credentials`。

若要將整個安裝環境搬移至新的 Linux 主機：
1. 將 `~/.config/google-lm/`（包含 `databases.toml`、若有使用的 `models.toml`、`service.env` 與 `wallets/`）複製至新主機，並維持資料夾 `0700` 與檔案 `0600` 權限。
2. 在新主機複製儲存庫並執行 `./deploy/install.sh`。
3. 執行 `glm service install` 與 `glm doctor`。由於所有筆記本狀態（來源、原始檔案 BLOB、文字區塊、向量、對話、筆記、權杖、工作與稽核紀錄）皆儲存在 Oracle AI Database 內，無須複製其他任何檔案。

---

## 7. 使用 `glm doctor` 進行問題排除

設定或診斷安裝環境時，請執行 `glm doctor`（或 `glm doctor --json`，或前往網頁介面「**設定 → 系統狀態**」）。所有檢查為 `ok` 或 `warning` 時結束代碼為 `0`；只要有任何一項為 `failure`，結束代碼即為 `1`。

| 檢查代號 | 範圍 | 檢查內容 | 修復方式（`warning` / `failure`） |
| :--- | :--- | :--- | :--- |
| `service.page_renderer` | 主機 | 使用與 pages/status 相同的探測，確認隔離的頁面轉譯器可啟動 | 安裝 Node 24 以上與 libseccomp2（Debian/Ubuntu）或 libseccomp（Fedora），再執行 make web |
| `config.directory` | 主機 | `~/.config/google-lm` 存在、為目前使用者所有，且權限為 `0700` | 執行 `chmod 700 ~/.config/google-lm` |
| `config.databases` | 主機 | `databases.toml` 存在、為目前使用者所有，且權限為 `0600` | 建立 `~/.config/google-lm/databases.toml`，並執行 `chmod 600 ~/.config/google-lm/databases.toml` |
| `config.models` | 主機 | 若 `models.toml` 存在，確認為目前使用者所有且權限為 `0600`；若未建立，則啟用自動模型偵測 | 執行 `chmod 600 ~/.config/google-lm/models.toml`，或移除空白的 `models.toml` 以啟用自動偵測（範本位於 `models.toml.example`） |
| `config.service.env` | 主機 | 若 `service.env` 存在，確認為目前使用者所有且權限為 `0600` | 執行 `chmod 600 ~/.config/google-lm/service.env` |
| `config.registry` | 主機 | `databases.toml` 語法正確並列出已設定的筆記本（尚未設定任何筆記本時為 `warning`） | 雲端請執行 `glm cloud create <slug> --profile <profile> --title "<title>"`。本機請先登記筆記本、依設定提供筆記本密碼並匯出管理員密碼，再執行 `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD` 與 `glm db init <slug> --title "<title>"` |
| `config.notebook` | 主機 | 命令列指定的 `--notebook SLUG` 已登記於 `databases.toml` | 執行 `glm db list` 查看已登記的筆記本代稱 |
| `config.credentials` | 筆記本 | 資料庫密碼（`password_env`／`password_file`）與選用的 PEM 錢包（`wallet_dir` 權限 `0700`、`ewallet.pem` 與 `tnsnames.ora` 權限 `0600`、`wallet_password_env`／`wallet_password_file`）可直接開啟而不需互動輸入 | 在 `service.env` 設定密碼與錢包密碼變數，確認 `wallet_dir` 權限為 `0700` 且 `ewallet.pem`、`tnsnames.ora` 權限為 `0600`，或執行 `glm cloud wallet <slug>` |
| `database.duplicate` | 筆記本 | 此筆記本 ID 未以不同連線設定重複登記 | 請從 databases.toml 移除重複的筆記本設定 |
| `database.connection` | 筆記本 | 以 `python-oracledb` thin 模式連線並量測往返延遲 | 確認 `dsn`、`user`、密碼與錢包設定；若雲端資料庫已停止，請執行 `glm cloud start <slug>` |
| `database.schema` | 筆記本 | `schema_migrations` 與目前程式版本一致，無待套用、未知或被修改的遷移項目 | 停止服務，執行 `glm db migrate <slug>`（或 `glm db migrate --all`）後再啟動服務 |
| `database.privileges` | 筆記本 | 資料庫帳號具備必要權限（`DB_DEVELOPER_ROLE`、`CTXAPP`） | 執行 `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD`（本機；Autonomous Database 為 `--admin-user ADMIN`）以授予 `DB_DEVELOPER_ROLE` 與 `CTXAPP`；`glm db check <slug>` 僅回報權限，用於授權後確認 |
| `database.vector_type` | 筆記本 | 資料庫可建立向量值 | 請使用 Oracle AI Database 26ai（23.26 以上）並執行 `glm db check <slug>` |
| `database.oracle_text` | 筆記本 | Oracle Text `WORLD_LEXER` 斷詞設定（`GLM_LEXER`）已建立 | 請人工調查並修復缺少或無效的 `GLM_LEXER` 斷詞設定 |
| `database.model_present` | 筆記本 | 資料庫內 ONNX 嵌入模型（`GLM_MULTILINGUAL_E5_SMALL`）依名稱存在於 `USER_MINING_MODELS` | 搭配 worker 執行 `glm db reembed <slug> --embedding oracle_onnx`；僅當該工作因 "No active embedding set" 失敗時，才執行 `glm db init <slug> --title "<title>"` |
| `database.job_handlers` | 筆記本 | 資料庫中所有待處理或排程的工作類型皆有對應的處理器 | 升級至支援該工作類型的版本並重新啟動服務 |
| `database.text_index` | 筆記本 | Oracle Text 全文索引（`CHUNKS_TEXT_IDX`）狀態有效，且無待同步項目或 `CTX_USER_INDEX_ERRORS` 錯誤 | 檢查 `CTX_USER_INDEX_ERRORS`，並以 `ctx_ddl.sync_index` 同步 `CHUNKS_TEXT_IDX` |
| `database.storage` | 筆記本 | 已使用儲存空間佔資料庫配額與 `quota_gb` 中較小者的比例（達 80% 時發出 `warning`；無法讀取資料庫配額時為 `unknown`） | 在配額用盡前匯出備份並移除不需要的來源，或調整 `databases.toml` 中的 `quota_gb` |
| `database.pool_budget` | 筆記本 | 設定的服務與用戶端連線池加一個診斷連線不超過 `GLM_SESSION_LIMIT`（預設 30）的 80% | 調低 `service.env` 中設定的連線池大小或行程數 |
| `database.sessions` | 筆記本 | 目前資料庫連線數佔 `GLM_SESSION_LIMIT` 比例（達 80% 或無法查詢時發出 `warning`） | 關閉未使用的外部連線，或調低 `GLM_POOL_MAX` |
| `database.inactivity` | 筆記本 | 估算本次連線重置後的 Always Free 7 天閒置停止期限 | 資訊提示（`ok`）；保持服務執行，若閒置滿 7 天自動停止可執行 `glm cloud start <slug>` |
| `work.worker` | 筆記本 | 最近 3 分鐘（180 秒）內有背景工作程序心跳紀錄（`ops_worker.seen_at`） | 啟動或重啟服務（`glm up` 或 `glm service restart`），並查看 `glm service logs` |
| `work.waiting` | 筆記本 | 佇列中待處理的工作（最久待處理工作超過 300 秒時發出 `warning`） | 檢查背景工作程序紀錄與資料庫連線 |
| `work.expired` | 筆記本 | 無執行中工作的租約過期（`lease_until` 早於目前時間） | 確認 `glm up` 或 `glm worker` 正在執行，以回收過期租約 |
| `work.overdue` | 筆記本 | 無已啟用的排程延遲超過 5 分鐘 | 確認背景工作程序正在執行，並於 `glm service logs` 檢查排程處理器 |
| `work.streaming` | 筆記本 | 無回答卡在 `streaming` 狀態超過 10 分鐘 | 查看 API 紀錄，取消受影響的回答後再重試 |
| `work.failed` | 筆記本 | 過去 24 小時內無失敗工作 | 在網頁介面「工作紀錄」查看失敗工作，排除原因後再重試 |
| `channels.bindings` | 筆記本 | `channel_bindings` 中所有啟用中的聊天綁定皆對應此主機 `channels.toml` 已設定的通道帳號 | 在 `~/.config/google-lm/channels.toml` 的 `[accounts.<name>]` 設定缺少的帳號，或執行 `glm channel unbind <slug> <binding-id>` 移除綁定 |
| `service.clock` | 筆記本 | 主機 UTC 時間與 Oracle `SYSTIMESTAMP` 時鐘差不超過 300 秒 | 啟用主機 NTP 時間同步（`sudo timedatectl set-ntp true`） |
| `service.clock_local` | 主機 | 主機 UTC 日期合理（年份 >= 2026） | 啟用系統時間同步 |
| `service.public_url` | 主機 | 當 `GLM_HOST` 非迴路位址時，已設定 `GLM_PUBLIC_URL` | 在 `service.env` 將 `GLM_PUBLIC_URL` 設為對外的 HTTPS 網址 |
| `service.trusted_proxies` | 主機 | 當 `GLM_PUBLIC_URL` 以 `https://` 開頭時，已設定 `GLM_TRUSTED_PROXIES` 以信任反向代理標頭 | 在 `~/.config/google-lm/service.env` 加入 `GLM_TRUSTED_PROXIES="127.0.0.1"`（或反向代理主機的 IP／CIDR） |
| `service.authentication` | 主機 | 對外監聽或已設定 `GLM_PUBLIC_URL` 時，已設定 `GLM_OWNER_TOKEN` 且 `GLM_AUTH_DISABLED=false` | 在 `~/.config/google-lm/service.env` 設定 `GLM_OWNER_TOKEN` 與 `GLM_AUTH_DISABLED=false` |
| `service.session_secret` | 主機 | 已設定 `GLM_SESSION_SECRET`，使瀏覽器工作階段可持續並供多個行程共用 | 在私有 `service.env` 中設定獨立的隨機 `GLM_SESSION_SECRET` |
| `service.owner_token_length` | 主機 | 已設定的擁有者權杖至少有 32 個字元 | 將過短的擁有者權杖換成較長的隨機產生值 |
| `service.web` | 主機 | 前端建置 `index.html` 存在，且 `build-info.json` 的 commit 與 Python 套件一致 | 在程式目錄執行 `deploy/build.sh` 或 `./deploy/install.sh` |
| `service.units` | 主機 | 若已安裝受管理的 systemd 服務單元檔案，確認其內容與目前版本所產生的設定一致 | 執行 `glm service refresh`（或 `glm service refresh --system`） |
| `service.embedding_file` | 主機 | 若快取 `multilingual_e5_small.onnx` 已存在則驗證 SHA-256 雜湊值；若尚未下載則提示將於 `glm db init` 時自動取得 | 若快取檔案損毀，請刪除 `~/.cache/google-lm/models/` 下的檔案並執行 `glm models fetch` |
| `service.disk` | 主機 | `GLM_SPOOL_DIR` 所在檔案系統剩餘空間至少 1 GiB（低於 1 GiB 時發出 `warning`） | 在暫存目錄所在磁碟釋出至少 1 GiB 空間，或將 `GLM_SPOOL_DIR` 指向空間充足的磁碟 |
| `service.backup` | 主機 | 設定 `GLM_BACKUP_DIR` 時，確認每本已登記筆記本皆有不超過 `GLM_BACKUP_MAX_AGE_HOURS`（36 小時）的 `<slug>-YYYYMMDDTHHMMSSZ[-N].glma` 檔案；在期限內驗證檔案與記錄校驗碼，不執行還原 | 執行 `glm archive backup --all --dir "$HOME/.local/share/google-lm/backups"`，並以 `glm service status` 檢查備份計時器 |
| `service.api` | 主機 | 本機 API `/api/v1/health` 與擁有者端點 `/api/v1/system/doctor` 正常回應且版本 commit 相符 | 啟動或重新啟動服務（`glm up` 或 `glm service restart`），使執行中的 API 與已安裝版本一致 |
| `models.config` | 主機 | `models.toml` 設定與預設槽位可正常解析，或（未建立 `models.toml` 時）自動偵測到至少一個已登入的 CLI 工具（`claude`、`codex`、`agy`、`grok`）或 API 金鑰 | 登入 `claude`、`codex`、`agy` 或 `grok`，或將 `models.toml.example` 複製為 `models.toml` 並設定模型 |
| `models.profile.<name>` | 主機 | 各模型已安裝 CLI 工具或設定 API 金鑰，且輸入上限足以容納固定對話指令 | 安裝 CLI 工具並登入、在 `service.env` 設定 `api_key_env` 指定的金鑰變數，或提高 `max_input_tokens` |
| `models.response.<name>` | 主機 | 加上 `--models` 時，模型於 `GLM_DOCTOR_MODEL_SECONDS` 期限內傳回首段文字（若 `fast` 槽位超過 2 秒則發出 `warning`） | 確認 CLI 登入狀態或 API 金鑰，或為 `fast` 槽位選擇延遲較低的模型 |
| `deadline` | 主機 | 整體診斷於 `GLM_DOCTOR_TOTAL_SECONDS` 時間上限內完成 | 檢查網路連線，並以 `glm doctor --notebook <slug>` 單獨檢測回應較慢的資料庫 |
