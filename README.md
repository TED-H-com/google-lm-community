# google-lm · 自架研究筆記本

[專案介紹與互動示範](https://ted-h-com.github.io/google-lm-community/) · [English](README.en.md) · [安裝](docs/INSTALL.zh-TW.md) · [檔案匯入](docs/IMPORT_SOURCES.md) · [備份與還原](docs/STORAGE.md) · [API](docs/API.md)

把文件、網頁、影音與筆記放進同一本筆記本。用中英文提問，點選回答旁的引用，就能核對當時的來源版本與原文段落。這是獨立的開源專案，與 Google 及 NotebookLM 無隸屬關係。

**完整工作區需要 Oracle AI Database 26ai。** 可用本機 Docker 的 [Oracle AI Database Free](https://www.oracle.com/database/free/get-started/)，或 Oracle Cloud 的 [Always Free Autonomous AI Database](https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/autonomous-always-free.html)（依區域、容量及帳戶資格）。Google Drive 等位置可存放來源與整本加密備份。

![湖畔漫步示範。左側是三份來源，中間回答柳樹環線長度，右側標亮 3.2 公里的原始段落。](docs/images/workspace-zh-Hant.png)

## 在本機問第一個問題

準備 Linux x86-64、Git、[uv](https://docs.astral.sh/uv/)、Node.js 24 以上、pnpm、libseccomp2 與本機 Docker Engine。帳號需能使用 Docker 的本機 socket。第一次執行會下載套件、資料庫映像與多語 E5 模型，請預留數 GB 磁碟空間。

```sh
git clone https://github.com/TED-H-com/google-lm-community.git
cd google-lm-community
./quickstart
```

1. 等終端機顯示 `Open / 開啟`，前往[本機網址](http://127.0.0.1:18880)，用 `~/.config/google-lm-community/owner-token` 檔案內容登入。請勿分享權杖。
2. 打開「湖畔漫步」，輸入「柳樹環線有多長？」。點引用數字，在[範例原文](examples/quickstart/willow-loop.md)核對 **3.2 公里**。遇到無效引用時，系統會保留無效標記並記錄警告。
3. 按 Ctrl+C 關閉服務與資料庫。筆記本保留在 Docker 資料卷，下次執行 `./quickstart` 即可繼續。

示範模式用本機搜尋及段落比對，免 API 金鑰。要生成回答或使用 [Studio](docs/STUDIO.md) 的心智圖、閃卡、測驗和語音摘要，請[設定模型](deploy/quickstart/README.md)。可用已登入的 Claude Code、Codex CLI、本機模型或 API。遠端模型會收到問題與選取的內容，額度和費用依帳戶與供應商而定。產生音訊還需設定語音服務。

## 哪些資料可以放在哪裡

| 需求 | 使用方式 |
|---|---|
| 讀取 Google Drive、OneDrive、Dropbox、WebDAV、S3 或本機資料夾 | [透過 rclone 預覽與匯入](docs/IMPORT_SOURCES.md)。重跑時可更新版本，遠端刪檔不會刪除筆記本內的副本。 |
| 把整本筆記本放到雲端或 NAS | [保存加密的 .glma 備份](docs/STORAGE.md)，排除應用程式憑證，回讀驗證後才回報成功。 |
| 沒有 Oracle 時查閱備份 | [離線搜尋原文](docs/READ_ARCHIVE.md)，列出來源、版本與字元位置。 |
| 在線編輯、向量搜尋、問答、排程及還原 | 每本筆記本各用一個 Oracle 26ai 資料庫或獨立 schema，保存檔案、版本、向量、對話與引用。 |

在另一個終端機用 `rclone config` 設定名為 `gdrive` 的 Google Drive 連線，即可先列出 `Research` 內可匯入的檔案。確認檔案內容與來源性質後，依[匯入教學](docs/IMPORT_SOURCES.md)授權寫入。

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research --provenance original
```

## 延伸使用

使用 MCP 連線後，在另一個終端機執行 `./quickstart glm audit reads welcome`，就能核對用戶端何時讀取了哪些來源。詳見[讀取稽核](docs/api/mcp.md#read-audit)與 [1.2.0 升級說明](CHANGELOG.md)。

- [安裝與維運](docs/INSTALL.zh-TW.md) · [雲端部署](docs/CLOUD.md) · [備份格式與還原](docs/BACKUP.zh-TW.md) · [架構](docs/ARCHITECTURE.zh-TW.md)
- [MCP 與 Joplin](docs/CONNECT.md) · [Telegram 與 Discord](docs/CHANNELS.md) · [發布 API](docs/api/publish.md)。`ted-brain` 是選用的外部發布端，啟動及匯入皆無須安裝。
- [貢獻指南](CONTRIBUTING.md) · [安全通報](SECURITY.md) · [MIT 授權](LICENSE) · [第三方授權](THIRD_PARTY_NOTICES.md)
