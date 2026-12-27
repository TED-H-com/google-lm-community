# 本機試用 · Local quickstart

在 Linux x86-64 的專案根目錄執行下列指令。先安裝 Git、[uv](https://docs.astral.sh/uv/)、Node.js 24 以上、pnpm、libseccomp2 和本機 Docker Engine。帳號需能使用 `/var/run/docker.sock`。首次執行需要網路，以便取得 Python 3.12、套件、Oracle AI Database Free 26ai 映像與多語 E5 模型。請為資料庫和建置預留數 GB 磁碟空間。

From a Linux x86-64 checkout, use Git, [uv](https://docs.astral.sh/uv/), Node.js 24+, pnpm, libseccomp2 and local Docker Engine with access to `/var/run/docker.sock`. The first run downloads Python 3.12 if needed, dependencies, Oracle AI Database Free 26ai and the multilingual E5 model. Allow several GB of disk space for the database and build.

```sh
./quickstart
```

1. 等待啟動器顯示 `Open / 開啟`，前往[本機網址](http://127.0.0.1:18880)。以文字編輯器開啟 `~/.config/google-lm-community/owner-token`，將內容貼進登入畫面，請勿分享。開啟「Lake walks · 湖畔漫步」，輸入「柳樹環線有多長？」。點開引用查看原文中的 **3.2 公里**。
2. 按 Ctrl+C 停止 API、背景工作和資料庫。重新執行 `./quickstart` 即可續用。三份[雙語範例](../../examples/quickstart)只在建立筆記本時匯入。
3. 預設由 Oracle Text 與本機 E5 搜尋。Demo 以詞彙比對摘錄段落，免金鑰即可試用引用流程。範例回答只在整段末尾附上引用，系統會逐句檢查，因此可能顯示只有部分內容有佐證。生成式回答與 Studio 需另設模型。

1. When the launcher displays `Open / 開啟`, visit the [local URL](http://127.0.0.1:18880). Open `~/.config/google-lm-community/owner-token` in a text editor and paste its contents into the sign-in form. Keep it private. Open **Lake walks · 湖畔漫步** and ask “How long is the Willow Loop?” Click a citation to check **3.2 km** in the source.
2. Ctrl+C stops the API, worker and database. Run `./quickstart` again to resume. The three [bilingual samples](../../examples/quickstart) are imported on notebook creation only.
3. Search uses Oracle Text and local E5 embeddings. The keyless Demo profile quotes passages by matching words. It adds one citation at the end of each passage. The checker looks for support sentence by sentence, so the example can show **partial** evidence. Configure a model for generative answers and Studio.

## 更換模型 · Choose a model

若已有登入的 Claude Code 或 Codex CLI，在 `~/.config/google-lm-community/models.toml` 中用以下範本取代示範設定，並換成帳戶可用的模型 ID。也可設定[本機模型或 API](../../models.example.toml)。遠端模型會收到提問和引用片段，用量、費用和限制依供應商及登入方式而異。

For a signed-in Claude Code or Codex CLI, replace the demo configuration in `~/.config/google-lm-community/models.toml` with the following. Set the runner to `claude` or `codex` and choose a model ID available to your account. [Local model and API examples](../../models.example.toml) are also available. Remote providers receive prompts and selected passages. Usage limits and charges depend on your account and authentication method.

```toml
[profiles.writer]
provider = "cli"
runner = "codex"
model = "REPLACE_WITH_YOUR_MODEL_ID"

[defaults]
chat = "writer"
fast = "writer"
```

## 命令列與資料位置 · CLI and data

在另一個終端機用 `./quickstart glm` 操作試用筆記本。若首次匯入中斷，請在重新啟動後補跑最後一行。啟動器隔離其他安裝的 `GLM_*` 環境變數，保留 `GLM_ARCHIVE_PASSPHRASE_FILE` 供備份工具使用。

Use `./quickstart glm` in a second terminal for this installation. Run the last line only if the first sample import was interrupted. The launcher ignores inherited `GLM_*` settings from other installations except `GLM_ARCHIVE_PASSPHRASE_FILE` for archive tools.

```sh
./quickstart glm models list
./quickstart glm db check welcome
./quickstart glm source list welcome
./quickstart glm search welcome "柳樹環線有多長？" -k 1
./quickstart glm source add welcome examples/quickstart/bird-hide.md \
  examples/quickstart/lakeside-shuttle.md examples/quickstart/willow-loop.md --wait
```

僅在可信任的 Docker 主機試用。能管理 Docker 的使用者可檢視容器環境中的 Oracle 管理密碼。

Use a trusted Docker host. Anyone with Docker administrator access can inspect the Oracle admin password in the container environment.

API 與 Oracle 只綁定本機的 18880 和 15260 埠。筆記本存在 Docker 的 `glm-community-<UID>-data` 資料卷，密碼和模型設定存在 `~/.config/google-lm-community/`。刪除資料卷會移除整本筆記本。請先[備份](../../docs/BACKUP.zh-TW.md)。若因斷電或程序異常導致容器仍在運作，確認沒有試用服務執行後，可用 `docker stop glm-community-$(id -u)` 停止它。

The API and Oracle listen on loopback ports 18880 and 15260. The notebook lives in Docker volume `glm-community-<UID>-data`. Keep the matching passwords and model settings in `~/.config/google-lm-community/`. Deleting the volume removes the notebook. [Back it up](../../docs/BACKUP.md) first. If an interruption leaves the container running, check the launcher has exited before using `docker stop glm-community-$(id -u)`.
