# 從 Google Drive 或其他資料夾匯入檔案

[English](#import-files-from-google-drive-or-another-folder)

把選定的檔案複製到一個筆記本。檔案、擷取文字、索引和引用版本都保存在 Oracle 26ai。來源端維持原狀。每次執行只讀指定資料夾的第一層，沒有背景監看或雙向同步。更新時可重跑相同指令。若要保存整本筆記本，請用[備份](STORAGE.md)。

1. 啟動 `./quickstart` 並保持執行，在另一個終端機進入專案根目錄。安裝 [rclone](https://rclone.org/install/)，執行 `rclone config` 設定名為 `gdrive` 的 [Google Drive](https://rclone.org/drive/) 連線。只匯入時，可選 `drive.readonly`，它能讀取該帳號可見的所有檔案。建議使用僅能存取指定資料夾的帳號。OAuth 憑證交給 rclone 管理。
2. 在 Drive 建立 `Research`，放入一份自己撰寫的 `report.pdf`。以下指令只列出檔名與大小。Google 文件、試算表與簡報會使用 rclone 匯出的 DOCX、XLSX、PPTX 檔名。大小為 `-1` 表示匯出前未知。

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research --provenance original
```

3. 只需建立一次專用[發布權杖](api/publish.md)。以下子行程將 JSON 寫到私人檔案，避免覆寫既有權杖。不要把權杖檔放在待匯入資料夾內。

```sh
token="$HOME/.config/google-lm-community/import.json"
(umask 077 && set -C && ./quickstart glm token create welcome --name importer --scope ingest --producer importer > "$token")
```

4. 確認內容後選取一個或多個檔案，每個檔名用一個 `--file`。若確認整批來源性質相同，可改用 `--all`。只有原始證據或其機器轉換才用 `original`。模型撰寫的內容請分批指定 `--provenance derived`。來源不明時，先查清楚或用 `derived`。

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research \
  --file report.pdf --provenance original --apply --token-file "$token"
```

輸出 `ready` 後可在筆記本檢視來源。每批最多 100 個檔案、每檔 20 MiB。支援 PDF、Markdown、TXT、HTML、CSV、TSV、EPUB、DOCX、XLSX、PPTX，略過隱藏檔、本機符號連結和 Drive 捷徑。請避免重名檔案。資料夾路徑及檔名決定身分，移動或改名會建立新來源，刪除雲端檔案不會刪除筆記本副本。整批中途失敗時，已完成的匯入會保留。版本衝突或擁有者接管時停止，請先檢查再重跑。

## Import files from Google Drive or another folder

The importer copies selected files into one Oracle 26ai notebook. Originals, extracted text, indexes and citation versions stay in Oracle. The importer only reads the source folder. Run it again to pick up changes. It has no background watcher and never propagates deletions. To save the whole notebook, use [backup](STORAGE.md).

Keep `./quickstart` running. In another terminal at the project root, [install rclone](https://rclone.org/install/) and run `rclone config`. Name your Google Drive remote `gdrive`. The [drive.readonly scope](https://rclone.org/drive/#drive-readonly) allows reading all files visible to the account. Prefer an account that can only access the intended files. Keep OAuth credentials in rclone. Use a dedicated folder with a short, stable name.

| Folder argument | Location |
|---|---|
| `gdrive:Research` | [Google Drive](https://rclone.org/drive/) |
| `office:Research` | [OneDrive](https://rclone.org/onedrive/) configured as `office` |
| `boxfiles:Research` | [Dropbox](https://rclone.org/dropbox/) configured as `boxfiles` |
| `archive:bucket/research` | [S3-compatible storage](https://rclone.org/s3/) configured as `archive` |
| `nas:Research` | [WebDAV](https://rclone.org/webdav/) configured as `nas` |
| `./examples/quickstart` | Local directory, no remote setup needed |

Preview filenames and sizes first. Google Docs, Sheets and Slides appear with their exported DOCX, XLSX and PPTX names when export is allowed. A size of `-1` means unknown before download.

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research --provenance original
```

Create a dedicated [publisher token](api/publish.md) once, outside the source folder. This subshell saves the JSON privately and refuses to overwrite an existing file.

```sh
token="$HOME/.config/google-lm-community/import.json"
(umask 077 && set -C && ./quickstart glm token create welcome --name importer --scope ingest --producer importer > "$token")
```

Choose files by exact name with repeated `--file` options. Use `--all` only after reviewing all eligible files. Mark independent evidence and machine conversions of it as `original`. Import model-authored material separately with `--provenance derived`. Check unknown origins or choose `derived`.

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research \
  --file report.pdf --provenance original --apply --token-file "$token"
```

For other installations use `glm token create` on the server, then run `uv run --project server --locked python tools/import_sources.py` from this checkout with the same arguments. Replace `welcome` with your notebook and set `--url` to the server origin. The default is `http://127.0.0.1:18880`. Remote connections require HTTPS. Keep this ingest-only token private. Revoke it with `./quickstart glm token revoke welcome --producer importer` when done.

- The importer reads one level of a folder, with a 2 MiB listing limit, at most 100 selected files and 20 MiB per file. It accepts PDF, Markdown, TXT, HTML, CSV, TSV, EPUB, DOCX, XLSX and PPTX. It skips hidden files, local symlinks and Drive shortcuts. Give files distinct names. The server may apply tighter limits.
- Filenames become visible source titles. The folder identifier is hashed. Keep the remote name, folder path, filename and publisher namespace stable. A renamed or moved file creates a new source. Don't repoint an existing remote name to another account.
- Each run checks the publisher inventory, downloads the selected bytes again and waits for each ingestion receipt. The server reuses a ready revision for identical bytes and metadata. Updated text creates a new evidence version. Some exports change bytes without changing text. The printed revision is the publisher revision.
- A failure stops the batch. Earlier writes remain. Check Activity and review any conflicts, timeouts or owner holds before rerunning. A worker may finish a pending job after the importer exits. Never include credentials or application configuration in the source folder.

These examples rely on the installed rclone backend and its account permissions. Local filesystem tests do not establish that your cloud account can export a particular document.
