# 筆記本備份、還原與遷移指南

在 google-lm 中，每一本筆記本都存放在獨立的 Oracle AI Database schema。**筆記本封存檔**（`.glma`）會將整本筆記本的所有資料——來源、原始檔案、擷取文字、段落、向量嵌入、對話、引文、筆記、Joplin 同步項目、排程與稽核紀錄——串流打包成單一且附帶雜湊校驗的檔案。封存檔不需要連線至資料庫即可離線驗證，並可還原至任何已初始化的筆記本資料庫。

---

## 1. 今晚立即備份

### 從命令列匯出單一筆記本

為避免不小心將可用的存取權杖與頻道密鑰寫入未加密檔案，`glm archive export` 要求明確選擇 `--encrypt`、`--without-credentials` 或 `--plain-credentials` 其中之一（若三者皆未指定，會以結束碼 `2` 拒絕執行）：

```sh
# 加密完整備份（包含存取權杖與頻道憑證）：
uv --directory server run glm archive export research \
  -o ~/backups/research.glma \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase

# 不含憑證的未加密封存檔（仍含私人內容）
uv --directory server run glm archive export research \
  -o ~/backups/research-clean.glma \
  --without-credentials

# 保留明文憑證的未加密封存檔（僅適用於受保護的本機儲存）：
uv --directory server run glm archive export research \
  -o ~/backups/research-plain.glma \
  --plain-credentials
```

匯出時預設拒絕已存在的目的地檔案。若要明確覆寫該檔案，請加上 `--overwrite`。

### 建立加密備份

若要將封存檔存放在共用磁碟、NAS 或雲端儲存空間，請加上 `--encrypt`。系統會使用 Argon2id（預設 64 MiB 記憶體、3 次迭代、4 通道；接受範圍為 8 MiB–1 GiB 記憶體、1–10 次迭代、1–16 通道）衍生金鑰，並以串流式 ChaCha20-Poly1305 驗證加密保護整個檔案。

為避免密語洩漏於系統行程列表（`ps`）或命令列歷史紀錄，密語**絕不**透過命令列參數傳遞，請改用密語檔案、環境變數或終端機互動式輸入（NFC 正規化後至少 8 個 Unicode 字元）：

系統讀取檔案的第一行。若檔案已存在，請確認其權限為 0600。請在其他安全的地方保存密語副本；沒有密語，就無法開啟使用該密語加密的封存檔。

```sh
# 將密語存放在權限 0600 的檔案中（建議用於排程與腳本）
install -m 0700 -d ~/.config/google-lm/secrets
# 只有在檔案不存在時才建立。
f=~/.config/google-lm/secrets/archive_passphrase
[ -e "$f" ] || [ -L "$f" ] || (
  umask 077
  set -C
  head -c 32 /dev/urandom | base64 > "$f"
)

uv --directory server run glm archive export research \
  -o ~/backups/research.glma \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

若在終端機直接執行，省略 `--passphrase-file` 即可互動式輸入兩次密語：

```sh
uv --directory server run glm archive export research -o ~/backups/research.glma --encrypt
```

### 每晚自動備份所有筆記本

`glm archive backup` 會針對每本筆記本在 `--dir` 目錄下建立 `<slug>-<YYYYMMDDTHHMMSSZ>.glma` 檔案。若名稱已存在，便在 `.glma` 前依序加上 `-1`、`-2` 等數字。寫入時會先使用唯一的 `.partial` 暫存檔（`.NAME.PID.RAND.partial`），完成並通過完整性驗證後才原子建立正式檔案，且不覆寫已存在的名稱；**只有在最新備份驗證成功後**，才會刪除超過 `--keep` 保留數量的舊備份：

```sh
uv --directory server run glm archive backup --all \
  --dir /var/backups/google-lm \
  --keep 14 \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

若未設定密語（且未傳入 `--plain-credentials`），`glm archive backup` 仍會照常建立備份：它會自動排除憑證、在每次執行時輸出 `(without credentials: no passphrase configured)`，並在 `--json` 輸出中標記 `"without_credentials": true, "encrypted": false`，以便健康檢查提示尚未啟用加密。若其中某本筆記本備份失敗（例如 Always Free 雲端資料庫目前處於停止狀態），`backup` 會針對該筆記本輸出一行清楚的錯誤訊息，繼續備份其餘筆記本，並在最後以結束碼 `1` 退出。

### 從網頁介面下載備份

打開筆記本後前往 **設定 → 備份與搬移**（**Settings → Backup and move**），若需要加密封存檔或一併包含憑證，請填入通關密語（至少 8 個字元），接著按一下 **下載封存檔**。僅在設定通關密語時才會包含憑證。在支援 `showSaveFilePicker` 的瀏覽器（如 Chromium）上，封存檔會直接串流寫入磁碟；在無檔案儲存選擇器的瀏覽器（如 Firefox、Safari）上，最多可在記憶體中接收 512 MiB，超過時會提示改在伺服器上執行 `glm archive export`。

下載、還原狀態或還原事件遇到無法讀取的筆記本憑證設定時，API 回傳
`503 notebook_configuration_unavailable`；變數名稱及檔案路徑只寫入伺服器日誌。

---

## 2. 離線驗證與檢視封存檔（無須資料庫）

不需連線至 Oracle 資料庫，即可離線驗證封存檔的每一筆紀錄、各資料表列數、資料表多重集 SHA-256 校驗碼，以及整檔 SHA-256 摘要：

```sh
uv --directory server run glm archive verify ~/backups/research.glma
```

驗證加密封存檔：

```sh
uv --directory server run glm archive verify ~/backups/research.glma \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

檢視封存檔資訊清單（來源筆記本標題與 ID、快照時間與 SCN、遷移紀錄、向量嵌入模型設定，以及各資料表的列數與位元組大小）：

```sh
uv --directory server run glm archive show ~/backups/research.glma
uv --directory server run glm archive show ~/backups/research.glma --json
```

所有 `glm archive` 子命令的結束碼（exit codes）定義如下：

| 結束碼 | 代表意義 |
| --- | --- |
| `0` | 執行成功 |
| `1` | 作業、資料庫或檔案系統錯誤（如快照過舊 `503 snapshot_too_old`、資料庫無法連線、還原中斷或失敗） |
| `2` | 參數用法錯誤或密語過短（`--encrypt` 少於 8 個字元，或執行 `export` 時未指定 `--encrypt`、`--without-credentials` 或 `--plain-credentials`） |
| `3` | 封存檔損毀、遭截斷、非 `.glma` 封存檔、超過大小上限（`archive_too_large`）、需要密語、密語不正確，或對未加密封存檔提供了密語（`archive_not_encrypted`） |
| `4` | 前置條件拒絕執行（目標筆記本非空白、目標尚未初始化、確認別名不符、封存檔來自更新版本的軟體或結構不符，或目標正在還原／處於未完成還原狀態） |

讀取與還原時強制執行的大小與 KDF 安全界限：

| 上限項目 | 預設值 | 環境變數 |
| --- | --- | --- |
| 單筆解壓縮紀錄 | `16 MiB` | `GLM_ARCHIVE_MAX_RECORD_BYTES` |
| 單一串流大型物件（LOB） | `4 GiB` | `GLM_ARCHIVE_MAX_LOB_BYTES` |
| 單一封存檔總紀錄數 | `25,000,000` | `GLM_ARCHIVE_MAX_RECORDS` |
| 解壓縮後總位元組數 | `25 GiB` | `GLM_ARCHIVE_MAX_INFLATED_BYTES` |
| HTTP 上傳檔案大小 | `20 GiB` | `GLM_ARCHIVE_MAX_UPLOAD_BYTES` |
| 暫存目錄（spool）總容量 | `22 GiB` | `GLM_ARCHIVE_MAX_SPOOL_BYTES` |
| Argon2id KDF 成本 | `64 MiB`、`3` 次迭代、`4` 通道（接受範圍：`8 MiB–1 GiB`、`1–10` 次迭代、`1–16` 通道） | `GLM_ARCHIVE_KDF_MEMORY_KIB`、`GLM_ARCHIVE_KDF_ITERATIONS`、`GLM_ARCHIVE_KDF_LANES` |

每個伺服器行程同一時間僅執行一個封存檔驗證，且在寫入還原標記或刪除任何結構物件之前，會先檢查目標資料庫的可用空間配額。
還原時會先將輸入複製為私人快照，並驗證及載入同一份快照。快照與上傳或複製的封存檔都會計入暫存目錄上限，因此還原結束前需要同時容納兩份檔案的空間。

---

## 3. 明天還原筆記本

### 回到前一版程式後還原備份

[回到前一版程式](INSTALL.zh-TW.md#回到前一版程式)時，將 `current` 與 `venv`
兩個連結指回前一版並重啟行程。資料庫保留新版的新增式遷移。前一版仍可讀取來源、
回答問題及匯入新資料，但 `glm doctor` 會回報未知版本（結束代碼 1）。舊版的封存檔
匯入與網頁還原會因新版遷移紀錄而拒絕執行（`needs_migration`，CLI 結束代碼 4）。

若要覆寫已升級的筆記本，請先停止寫入行程。即使連結指向舊版，也要使用 `releases/`
下認得所有已套用遷移的新版執行檔。若自動復原已移除新版，請先重新升級。
還原自己的加密備份時，請將範例路徑換成升級時顯示的新版路徑。

```sh
new="$HOME/.local/share/google-lm/releases/release-NEW"
GLM_ARCHIVE_PASSPHRASE_FILE="$HOME/.config/google-lm/secrets/archive_passphrase" \
  "$new/bin/glm" archive import "$HOME/backups/research.glma" --into research \
  --replace --yes-replace research --with-credentials
```

覆寫會捨棄備份之後的變更。未加密的備份請省略通行密語與 `--with-credentials`，
還原後須重新核發權杖並設定其他憑證。匯入程式載入備份後會套用新版遷移。
請重啟所選版本並核對還原的來源與引用。下列復原指令（包括 `db migrate` 與
`archive restore-clear`）也請使用同一個相容的執行檔。

### 還原至全新的空白筆記本

預設情況下，`glm archive import` 與網頁上傳表單**不會載入憑證資料**，包括存取權杖、頻道聊天室綁定與配對碼，舊版封存檔也一樣。擁有者必須重新配對聊天室。若要**災難還原您自己的備份**，請加上 `--with-credentials`（或在網頁介面勾選 **「這是我自己的備份：一併帶入存取權杖與頻道憑證」**），以還原封存檔中包含的憑證：

1. 先準備好已初始化的空白筆記本資料庫（本機執行 `glm db bootstrap` 與 `glm db init`，或雲端執行 `glm cloud create`）。執行 bootstrap 前，先登記目標筆記本，在執行命令的 shell 匯出管理員密碼，並依登錄項目指定的來源提供筆記本密碼（若使用 `password_env`，也要匯出該密碼）：

   ```sh
   # 本機 Oracle Free 容器；匯出的管理員密碼為 GLM_ORACLE_PASSWORD。
   uv --directory server run glm db bootstrap research_restored \
     --admin-user SYSTEM \
     --admin-password-env GLM_ORACLE_PASSWORD
   uv --directory server run glm db init research_restored --title "Placeholder"
   ```

2. 將封存檔匯入空白筆記本（災難還原自己的備份時請加上 `--with-credentials`）：

   ```sh
   # 災難還原自己的備份（一併帶入存取權杖與頻道憑證）：
   uv --directory server run glm archive import ~/backups/research.glma \
     --into research_restored \
     --with-credentials \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase

   # 匯入他人分享的封存檔（預設排除憑證）：
   uv --directory server run glm archive import ~/shared/colleague.glma \
     --into research_restored
   ```

3. 或透過網頁介面還原：開啟該空白筆記本，前往 **設定 → 備份與搬移**，選擇 `.glma` 封存檔（若已加密請輸入通關密語），若為自己的備份請勾選 **「這是我自己的備份：一併帶入存取權杖與頻道憑證」**，再按一下 **還原**。畫面會即時串流顯示還原進度；即使關閉瀏覽器分頁，伺服器仍會在背景完成還原。

`import` 執行時的保障機制：

- 在改動目標資料庫之前，會先完整驗證封存檔，並以保守估算檢查目標配額是否足以容納重建的結構、資料列、LOB，以及一般、全文與向量索引。此估算可能拒絕實際上放得下的還原。可用空間是設定的資料庫大小，與使用者在預設表空間的配額（已授予 `UNLIMITED TABLESPACE` 或配額為無限時視為無限）之中較小者，再扣掉還原不會刪除的區段。若無法讀取該配額，還原會在刪除任何內容之前拒絕。
- 確認目標資料庫已完成初始化且沒有任何內容，並確認封存檔中的所有資料表與欄位皆屬於目標資料庫可封存的結構。使用者或工作建立的資料列（包括排程與稽核紀錄）需要確認覆寫；初始化時記錄且未變更的資料列會被忽略，工作程序在其初始化資料列留下的心跳也不影響空白狀態。在開始記錄初始化資料列之前建立的筆記本，因無法辨識既有資料列，也可能需要確認覆寫。
- 在刪除任何物件之前，會在同一個交易中寫入持久化還原標記（`ARCHIVE_RESTORE`）與遷移紀錄哨兵校驗碼。若還原途中有行程被強制終止或資料庫進入維護停機，該筆記本會立即停止回報 `ready`、拒絕一般 API 請求（對擁有者回傳 `409 restore_incomplete`），且 `glm db check` 與 `glm archive status <slug>` 都會明確標示還原未完成；重新執行 `glm archive import`（或在網頁介面按一下 **重新還原**）即可乾淨重跑並完成還原。
- 若還原在刪除任何資料表物件之前就已停止（或在 `migrating` 階段後已透過 `glm db migrate` 完成後續遷移），擁有者可檢查並清除殘留的還原標記而無須重新匯入：

  ```sh
  uv --directory server run glm archive restore-clear research_restored
  ```

- 若封存檔是由舊版軟體所建立，系統會先以舊版資料表結構載入資料，再依序套用後續的資料庫遷移（migrations），使結果與原地升級完全一致。
- 自動整理時間點狀態：快照當下處於 `running` 的工作會轉為 `queued`（並將嘗試次數減 1，確保還原後能重新執行）、清除 worker 租約欄位（`locked_by`、`lease_until`）、將串流中斷的訊息標記為 `failed`，並在 `audit_log` 新增一筆 `notebook.restored` 稽核紀錄。
- 載入完成後，會逐表比對列數與 SHA-256 內容校驗碼（未開啟 `--with-credentials` 時會比對遮罩後的校驗碼），並實際執行一次全文檢索（`CONTAINS`）與向量近似檢索（`VECTOR_DISTANCE`），確認索引可正常查詢。

### 覆寫既有筆記本（`--replace`）

若要將封存檔還原並覆寫已經有內容的筆記本，請加上 `--replace`。在互動式終端機下系統會要求輸入目標筆記本的別名（slug）以茲確認；若在自動化腳本中執行，請搭配 `--yes-replace <SLUG>`：

```sh
uv --directory server run glm archive import ~/backups/research.glma \
  --into research \
  --replace \
  --yes-replace research \
  --with-credentials \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

---

## 4. 在本機 Oracle Free 與 Always Free Autonomous AI Database 之間遷移

### 從本機資料庫遷移至雲端 Autonomous AI Database

1. **從本機筆記本匯出封存檔：**

   ```sh
   uv --directory server run glm archive export research \
     -o ~/backups/research.glma \
     --encrypt \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
   ```

2. **建立並初始化雲端 Autonomous AI Database 筆記本**（此步驟會自動下載 wallet、登錄至 `~/.config/google-lm/databases.toml`，並上傳 384 維度 `multilingual_e5_small` ONNX 多語嵌入模型）：

   ```sh
   uv --directory server run glm cloud create research_cloud \
     --profile default \
     --title "研究筆記"
   ```

   *（若您已在 OCI 主控台手動建立 Autonomous Database，請將 wallet 解壓縮至 `~/.config/google-lm/wallets/research_cloud/`，於 `~/.config/google-lm/databases.toml` 新增 `[databases.research_cloud]` 設定，並依照上方「還原至全新的空白筆記本」的密碼準備步驟，將管理員密碼匯出為 `GLM_ADMIN_PASSWORD`。接著依序執行 `glm db bootstrap research_cloud --admin-user ADMIN --admin-password-env GLM_ADMIN_PASSWORD` 與 `glm db init research_cloud --title "研究筆記"`。）*

3. **將封存檔匯入雲端筆記本：**

   ```sh
   uv --directory server run glm archive import ~/backups/research.glma \
     --into research_cloud \
     --with-credentials \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
   ```

   - **當兩端都使用相同的 `oracle_onnx` 嵌入模型時：** `import` 會以 `executemany` 批次載入相容的段落向量。向量齊全時無須重建。若備份時正在重建向量，請用 `--json` 查看匯入結果的 `reembedding` 欄位。
   - **當本機測試筆記本使用 `fake` 嵌入模型、而雲端目標使用 `oracle_onnx` 時：** `import` 會先載入所有來源、版本、段落與對話，並自動排入 `notebook.reembed` 背景工作，由 worker 批次計算正式的 ONNX 向量。

4. **切換慣用別名（選用）：** 確認 `glm archive import` 完成並顯示 `"ok": true` 後，您可在 `~/.config/google-lm/databases.toml` 中將 `[databases.research]` 指向雲端資料庫連線。

### 從雲端 Autonomous AI Database 遷回本機資料庫

1. 確認雲端資料庫處於啟動狀態（若已停止，請先執行 `uv --directory server run glm cloud start research_cloud`）。
2. 直接將雲端筆記本複製到本機已初始化的空白筆記本（加上 `--with-credentials` 可一併帶入存取權杖與頻道憑證）：

   ```sh
   uv --directory server run glm archive copy research_cloud research_local --with-credentials
   ```

---

## 5. 複製筆記本或移除憑證後分享給他人

### 在兩個已登錄的資料庫之間直接複製

`glm archive copy` 會將 `SOURCE_SLUG` 匯出至暫存檔、還原至 `TARGET_SLUG`，並在結束時自動清除暫存檔。預設會排除憑證；若要連同權杖搬移自己的筆記本，請加上 `--with-credentials`：

```sh
# 僅複製內容、不含憑證（預設）：
uv --directory server run glm archive copy research research_experiment

# 完整複製（包含存取權杖與頻道憑證）：
uv --directory server run glm archive copy research research_clone --with-credentials
```

### 移除憑證後交付給他人（`--without-credentials`）

**分享前請先檢查內容。** 指定用來儲存[研究對話](adr/0001-research-history.md)的筆記本含有擁有者的對話及其他筆記本的引文。即使原始來源已刪除，收件者以擁有者身分還原後仍可閱讀這些副本。刪除回答或對話僅影響之後的匯出，先前的封存檔仍有副本。

確認收件者可閱讀封存檔內的全部內容後，請於匯出時加上 `--without-credentials` 排除憑證。在網頁介面下載時，可不填密語或勾選**「不包含存取權杖與其他憑證」**。

```sh
uv --directory server run glm archive export research \
  -o ~/shared/research-clean.glma \
  --without-credentials

# 或直接複製到另一個資料庫：
uv --directory server run glm archive copy research shared_copy --without-credentials
```

`--without-credentials` 會省略存取權杖、所有頻道綁定與配對碼（包含已使用的配對碼）、參照這些資料的資料列，以及種類以 `channel.` 開頭的每一項工作。因此，與綁定相關的頻道收件與傳送歷程也不會包含在內。留下來的資料列不會指向被略過的工作：可為空、參照 `jobs` 的外鍵若指向這類工作，匯出時寫成 null。不含憑證的還原會先清除該欄，再刪除那些工作，舊封存裡仍帶有這些工作時也一樣。標記為憑證的欄位會設為 `NULL`，來源、段落、向量、對話、引文、筆記與 Joplin 同步內容則會保留。


## 還原維護與目前的搬移限制

所有寫入行程必須先更新程式並套用遷移 091。輸入筆記本名稱確認取代後，程式先驗證完整
封存檔，再等待已開始的交易完成，關閉寫入並更新世代編號，才開始刪除資料表。先前已開始
的工作，即使正在其他行程等待模型，也不能寫入還原後的筆記本。還原完成後請重新啟動
獨立的訊息輪詢行程。尚未刪除物件的失敗標記可用 `glm archive restore-clear <slug>` 清除；
已開始刪除時，用同一份檔案重試，或匯入還原前已驗證的備份回復。

目標必須先套用目前程式的遷移。還原使用兩個連線（API 的 `GLM_POOL_MAX >= 2`，CLI 的
`GLM_CLIENT_POOL_MAX >= 2`），心跳與大型物件
寫入分開提交。

還原時會取消封存檔中排隊或執行中的 `notebook.reembed` 工作。若模型或嵌入參數不同、
內建 ONNX 模型的雜湊值缺漏或不符，或未刪除的來源有任何現行段落在使用中的向量集裡缺少向量，
系統會為目的端模型排入一項新的重建工作。JSON 結果的 `reembedding.job_id` 會列出工作 ID，無須重建時 `reembedding` 則為 `null`。
重建期間仍可使用關鍵字搜尋。

歷史文字保留原樣。匯入會記錄原筆記本的代稱與公開網址，筆記顯示、編輯、Joplin 匯出與同步時，會將已確認
屬於原筆記本的附件與引文連結解析到目前的筆記本。再次複製仍有效；其他筆記本與外部網站
的連結不變。未記錄公開網址的舊封存檔只能確認相對連結。

中繼資料記錄上限為 1 MiB，JSON 欄位為 1,048,576 個 Unicode 碼點，巢狀深度 64，
資料表與每表欄位各最多 1024。上傳與複製的暫存檔在 `GLM_SPOOL_DIR`，匯出暫存檔在
目的檔案旁。磁碟空間不足時停止並清除本次暫存；程序被終止留下的 PID 暫存檔會在下次
清理時移除，仍存活程序（含同一程序）的檔案會保留。目錄上限在每次寫入時以檔案鎖檢查。
結束碼沿用現有行為：結構不相容 `schema_mismatch` 為 1（不是 4）；較新版本等前置條件拒絕為 4。


### 第二輪修正：還原寫入防護

所有寫入行程必須使用新版程式並套用遷移 091。還原先等待已開始的資料庫交易結束，
再關閉寫入並更新世代編號。先前已開始的工作（包括沒有占用連線、正在等待模型的工作）
不能寫入還原後的筆記本。API 請求與工作排程會自動建立新的操作範圍；還原完成後請重新
啟動獨立的訊息輪詢行程。自訂整合每次操作應使用 `glm.archive.fence.operation()`，不可
在同一次模型等待或重試途中重設。取得連線不增加查詢；每個交易第一次寫入增加一次
往返，每次 13 ms 時約為 13 ms。世代編號併入既有的連線初始化與就緒狀態查詢；
快取過期只能造成拒絕與重試，不會讓先前的操作寫入還原後的筆記本。

若還原行程在 `migrating` 階段被終止，請先等心跳租約到期（預設 60 秒），再執行
`glm db migrate <slug>` 與 `glm archive restore-clear <slug>`。若步驟涉及 `archive_fence`，遷移工作階段會在執行前及記錄步驟前取得獨占鎖，確認還原標記未變且租約已到期。檢查失敗時會回復 DML 變更。Oracle 會隱含提交 DDL，即使第二次檢查失敗，也無法復原已提交的 DDL。
心跳租約尚未到期時會拒絕復原，避免與仍在執行的還原互相干擾。

心跳連線被中斷時，還原會以新的連線記錄失敗；若仍無法寫入，會明確告知擁有者原因。
匯出在傳送資料前，遇到資料表定義變動會在 60 秒內重取快照。Joplin 的 GET、HEAD 與範圍
下載會回傳解析後的內容與精確長度；匯入筆記的 PROPFIND 省略選用的內容長度欄位，避免
列出目錄時逐筆讀取大型物件。儲存的原始文字與同步資料不會因此改寫。
