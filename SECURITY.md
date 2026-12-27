# 安全通報 · Security policy

請透過 [GitHub 私密安全通報](https://github.com/TED-H-com/google-lm-community/security/advisories/new)聯絡維護者。若看不到通報按鈕，請只在 issue 詢問私下聯絡方式。漏洞細節請留在私人管道，避免在公開 issue、討論串或 pull request 貼出。

Use [GitHub private vulnerability reporting](https://github.com/TED-H-com/google-lm-community/security/advisories/new). If it is unavailable, open an issue asking only for a private security contact, as described in [GitHub's guide](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately). Keep vulnerability details out of public issues, discussions and pull requests.

請提供影響範圍、版本或 commit、安裝方式及使用合成資料的最小重現步驟。請勿附上真實筆記本、備份、截圖中的私人資料、錢包、API 金鑰、Cookie、權杖或 rclone 設定。已曝光的憑證應立即撤銷並更換。

Include impact, version or commit, installation method and minimal reproduction steps using synthetic data. Omit real notebooks, archives, private screenshots, wallets, API keys, cookies, tokens and rclone configurations. Revoke and replace exposed credentials promptly.

## 自架時的資料邊界 · Deployment boundaries

- 快速啟動僅供本機使用。對外提供服務請先閱讀[部署指南](docs/INSTALL.zh-TW.md)，設定 HTTPS 與驗證。Keep quickstart on loopback. Follow the [deployment guide](docs/INSTALL.md) for HTTPS and authentication before exposing a service.
- 匯入使用專用的 `ingest` 權杖。Use scoped tokens for [imports](docs/IMPORT_SOURCES.md). Keep the owner token and provider credentials outside source folders and version control.
- 遠端模型、轉錄與語音服務可能收到內容。Remote models, transcription and speech providers may receive prompts, passages, files or generated text. Check the chosen provider before processing confidential data.
- 備份仍含筆記本內容。Store [encrypted backups](docs/STORAGE.md) separately from their passphrases. Omitting application credentials does not redact private text in documents and conversations.
- 只在自己有權測試的隔離環境重現問題。Use isolated environments and accounts that you have permission to test.
