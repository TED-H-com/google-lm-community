# 把筆記本備份到 Google Drive · Back up to Google Drive

| 目的 · Goal | 工具 · Tool | Oracle 26ai |
|---|---|---|
| 匯入文件並持續保有版本 · Import documents with version history | [import_sources.py](IMPORT_SOURCES.md) | 需要 · Required |
| 保存整本加密快照 · Save a complete encrypted snapshot | `notebook_backup.py save` | 需要 · Required |
| 下載及驗證 · Fetch and verify | `notebook_backup.py fetch` | 不需要 · Offline database OK |
| 搜尋快照中的原文 · Find source passages | [read_notebook.py](READ_ARCHIVE.md) | 不需要 · Offline database OK |
| 還原成可編輯的筆記本 · Restore an editable notebook | [glm archive import](BACKUP.md) | 需要 · Required |

原始檔可以繼續放在 Drive。匯入時會把所選檔案複製進筆記本。完整工作區的檔案、向量、引用、筆記、對話與工作佇列都在同一個 Oracle schema。這裡的備份是一份指定時間的副本，沒有雙向同步或自動刪除。

Keep source files in Drive. Imports copy selected files into a self-contained Oracle notebook with the raw documents, vectors, citations, notes, conversations and job queue. Each backup captures a point in time. There is no two-way sync or automatic deletion.

## 1. 選目的地 · Choose a destination

安裝 [rclone](https://rclone.org/install/) 並執行 `rclone config`。以下範例建立名為 `gdrive` 的 Google Drive 連線。上傳後會回讀，請授予專用資料夾的讀寫權限，限縮帳戶可見範圍。只讀權限適用於匯入與下載。Google Drive 的 `drive.file` 只支援該應用程式可存取的檔案，請先測試新建資料夾。避免同名項目與捷徑。

[Install rclone](https://rclone.org/install/) and run `rclone config`. These examples use a Google Drive remote named `gdrive`. Use a dedicated account and folder with write and read access for upload and verification. Read-only access works for import and download. The Drive `drive.file` scope limits file visibility, so test with a newly created folder. Avoid duplicate filenames and shortcuts.

| 位置 · Location | 目的地範例 · Destination |
|---|---|
| [Google Drive](https://rclone.org/drive/) | `gdrive:NotebookBackups` |
| [OneDrive](https://rclone.org/onedrive/) | `office:NotebookBackups` |
| [Dropbox](https://rclone.org/dropbox/) | `boxfiles:NotebookBackups` |
| [WebDAV](https://rclone.org/webdav/) / NAS | `nas:NotebookBackups` |
| [S3](https://rclone.org/s3/) | `archive:my-bucket/notebooks` |
| 本機既有資料夾 · Existing local directory | `"$HOME/NotebookBackups"` |

上表各名稱由你設定。請勿在命令列貼上 OAuth 權杖、密碼或帶憑證的網址。檔案存取權、傳輸成本和容量由目的地決定。上傳後的完整回讀會產生下載流量。

Remote names are examples. Keep OAuth tokens, passwords and credential-bearing URLs out of command lines. Provider permissions, storage quotas and transfer charges apply, including one full download to verify each upload.

## 2. 建立密碼檔 · Make a key file once

先啟動 `./quickstart`。在另一個終端機的專案根目錄執行下列指令。這會建立隨機密碼，拒絕覆寫既有檔案。請另外安全保管密碼，遺失就無法解密。**密碼不可放進備份或匯入資料夾。**

Start `./quickstart`. Run this in a second terminal at the repository root. The command creates a random passphrase and refuses to overwrite an existing file. Keep a separate, secure recovery copy. Losing the passphrase makes the backup unreadable. **Keep the key outside both import and backup folders.**

```sh
key="$HOME/.config/google-lm-community/archive-key"
(umask 077 && set -C && head -c 32 /dev/urandom | base64 > "$key")
```

## 3. 保存及下載 · Save and fetch

```sh
./quickstart python tools/notebook_backup.py save welcome gdrive:NotebookBackups \
  --passphrase-file "$key"
```

保存成功會輸出 `verified: true` 以及 `path`。請把完整路徑另存於可信位置，包含 UTC 時間和檔案的 SHA-256。只傳送已加密且排除應用程式憑證的封存。來源、對話、筆記中自行輸入的敏感文字仍會保留。遠端可看見檔案大小與時間。若傳輸或驗證失敗，請檢查目的地是否留下未驗證的檔案。工具不會刪除先前備份。

Success returns `verified: true` and `path`. Record that exact path somewhere trusted. Its filename includes the UTC timestamp and SHA-256 of the encrypted file. The tool encrypts before upload and omits application credentials. Sensitive text in sources, chats and notes stays inside the encrypted copy. The provider can see size and timing. Failed transfers may leave an unverified object. Check the destination before retrying. The helper never prunes previous backups.

把下列 `snapshot` 換成上一步輸出的完整 `path`，保留原檔名。下載和搜尋可在另一台裝有 uv、rclone 及這份程式碼的電腦執行，指定正確的密碼檔。目標檔案必須尚未存在。

Replace `snapshot` below with the exact `path` from save, including its original filename. Fetch and search also work on another machine with this checkout, uv, rclone and the key file. Choose a new output filename.

```sh
snapshot='gdrive:NotebookBackups/REPLACE_WITH_SAVED_FILENAME.glma'
uv run --project server --locked python tools/notebook_backup.py fetch "$snapshot" \
  "$HOME/recovered.glma" --passphrase-file "$key"
uv run --project server --locked python tools/read_notebook.py \
  "$HOME/recovered.glma" '柳樹' --passphrase-file "$key"
```

`fetch` 會先驗證檔名中的雜湊、加密及封存內容，通過後才建立檔案。它只接受此工具的備份命名格式。一般 `.glma` 可直接用 [glm archive verify](BACKUP.zh-TW.md) 驗證。暫存位置請預留兩份封存空間，預設每份上限 20 GiB，單次傳輸最多兩小時。

`fetch` checks the filename digest, encryption and archive contents before publishing the file. It accepts the naming convention used by this tool. For other `.glma` files use [glm archive verify](BACKUP.md). Allow two archives' worth of temporary disk space under `~/.cache/google-lm-community/` for save. Fetch stages beside the destination. The default limit is 20 GiB per archive and each transfer times out after two hours.

## 4. 還原 · Restore

先在另一個 Oracle 26ai 空白 schema 設定並初始化 `research_restored`，詳見[還原步驟](BACKUP.zh-TW.md)。以下命令使用一般安裝的設定檔。保留原本的筆記本，驗證來源及引用後再切換。權杖和頻道配對須重建。

Follow [the restore guide](BACKUP.md) to configure and initialize `research_restored` in a separate empty Oracle 26ai schema. These commands use the standard installation's configuration. Keep the original notebook until you have verified sources and citations. Reissue tokens and pair channels again.

```sh
uv --directory server run glm archive import "$HOME/recovered.glma" \
  --into research_restored --passphrase-file "$key"
uv --directory server run glm db check research_restored
uv --directory server run glm source list research_restored
```
