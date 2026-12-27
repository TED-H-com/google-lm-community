# 參與開發 · Contributing

歡迎用繁體中文或英文回報問題、補文件或送出 pull request。請先用[三份範例](examples/quickstart)重現問題，註明版本、作業系統、步驟、預期與實際結果。安全問題請依[私下通報流程](SECURITY.md)處理。

Issues, documentation fixes and pull requests are welcome in English or Traditional Chinese. Reproduce problems with [sample data](examples/quickstart) and include the revision, OS, steps, expected behavior and observed result. Use [private reporting](SECURITY.md) for security issues.

## 本機開發 · Local development

先看[快速開始](README.md)與[開發指南](docs/DEVELOPMENT.md)。使用 Python 3.12、uv、Node.js 24 以上及 pnpm。`make tools-check` 另外需要 rclone，可離線測試資料夾匯入、加密傳輸與封存讀取，無需雲端帳戶。

Start with the [quickstart](README.en.md) and [development guide](docs/DEVELOPMENT.md). Use Python 3.12, uv, Node.js 24+ and pnpm. The standalone tools checks also need rclone and exercise imports, archive transfers and offline reading without cloud credentials.

```sh
uv --directory server sync --locked
pnpm --dir web install --frozen-lockfile
make tools-check
```

完整測試會建立並清除 schema。只可使用自己專用的拋棄式 Oracle Free 測試資料庫。先讀[開發環境說明](dev/README.md)，在乾淨的測試環境匯出以下變數，勿使用正式資料庫或快速啟動的資料卷。

The full suite creates and drops schemas. Use a dedicated, disposable Oracle Free instance. Read the [local database guide](dev/README.md) first. Run the following in a clean development environment with a free local port, separate from quickstart and production.

```sh
export GLM_ORACLE_CONTAINER=glm-oracle-8
export GLM_ORACLE_PORT=15268
export GLM_ORACLE_PASSWORD="T6$(openssl rand -hex 12)"
export GLM_TEST_ADMIN_USER=SYSTEM
export GLM_TEST_ADMIN_PASSWORD="$GLM_ORACLE_PASSWORD"
export GLM_TEST_ADMIN_DSN="127.0.0.1:$GLM_ORACLE_PORT/FREEPDB1"
make dev-db
make check
```

既有測試資料庫需沿用建立時的密碼。暫存資料放在磁碟，勿使用 tmpfs。完成後依[本機資料庫說明](dev/README.md)清理自己建立的測試容器與資料卷。

Reuse the original password for a previously created test database. Keep test data on disk, outside tmpfs. After testing, use the [local database guide](dev/README.md) to remove only your disposable resources.

## 送出前 · Before opening a pull request

- 一次處理一件事，說明原因、驗證結果與已知限制。Keep each change focused and report the checks you ran and any limitations.
- 保留原始證據與模型衍生內容的區別，測試舊版引用。Preserve provenance and versioned citation ranges. Add a regression test for fixes.
- 資料庫遷移採新增檔案。Follow [AGENTS.md](AGENTS.md) for database boundaries and add new numbered migrations.
- 介面修改遵循[設計規範](web/DESIGN.md)，提供繁中與英文、明暗主題的窄版及寬版截圖。Check both languages, themes and narrow and wide layouts for UI changes.
- 僅提交有權分享的程式與合成資料，保留第三方聲明。Contribute only code and sample data you can share under the [project license](LICENSE). Keep [third-party notices](THIRD_PARTY_NOTICES.md) intact.
