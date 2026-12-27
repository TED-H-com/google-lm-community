# Connect a notebook / 連接筆記本

Create a read token in Notebook Settings → Access tokens. Copy the appropriate
recipe from Settings → Connect or run `glm connect SLUG`. Add write scope only
when the client must save conversations or add sources.

在「筆記本設定 → 存取權杖」建立具有讀取權限的權杖，再從「連接工具」複製設定，或執行
`glm connect SLUG --language zh-Hant`。需要儲存對話或新增來源時，才加入寫入權限。

For a server at `https://notebooks.example`, notebook `research`:

```sh
claude mcp add --transport http glm-research https://notebooks.example/mcp/research --header 'Authorization: Bearer <YOUR_NOTEBOOK_TOKEN>'
```

For a local database registry, Claude Desktop's `claude_desktop_config.json`:

```json
{"mcpServers":{"glm-research":{"command":"glm","args":["mcp","--notebook","research","--read-only"]}}}
```

`glm` must be on the client's PATH, or use its absolute executable path. The local
client needs the normal database registry and secrets; it does not need an HTTP
server or a bearer token. The worker still processes pending sources.

Codex `~/.codex/config.toml`:

```toml
[mcp_servers."glm-research"]
url = "https://notebooks.example/mcp/research"
bearer_token_env_var = "GLM_NOTEBOOK_TOKEN"
```

Set `GLM_NOTEBOOK_TOKEN` in the launching environment. This uses Codex's documented
HTTP bearer environment setting ([official MCP documentation](https://learn.chatgpt.com/docs/extend/mcp)).

Joplin Settings → AI:

```text
Provider: OpenAI-compatible
Base URL: https://notebooks.example/v1
API key: <YOUR_NOTEBOOK_TOKEN>
Model: research
```

Turn on AI and, for a public domain, allow remote AI providers. Joplin's initial
Responses request receives 404 and automatically falls back to chat completions.
Read scope is sufficient for unsaved questions.

在 Joplin 的「設定 → AI」啟用 AI，選擇 OpenAI 相容提供者。基底網址填入上方 `/v1` 網址，
API 金鑰填入筆記本權杖，模型填入筆記本代稱。公開網域需允許遠端 AI 提供者。Joplin 會自動
改用聊天完成端點，不需要修改用戶端。

All source lists retain exact citation ranges. Click a source link in an answer
to open the notebook's source viewer on the cited range; the link names the source,
its version and the character range, so it keeps working after the notebook rebuilds
its passages. Model-authored notes remain marked “derived”; they do not count as
independent evidence.

If a notebook is not ready (its database needs a migration, a cloud database is
stopped, or it does not answer), clients say so instead of hiding it: MCP
`list_notebooks` and `/v1/models` show the reason and the command to run, for example
`glm db migrate research` or `glm cloud start research`.

答案中的來源連結會開啟筆記本的來源檢視，並標出引用的範圍；連結記錄來源、版本與字元範圍，
筆記本重建段落後依然有效。筆記本尚未就緒時（需要資料庫遷移、雲端資料庫已停止或無法連線），
`list_notebooks` 與 `/v1/models` 會說明原因與應執行的指令。

See [MCP API](api/mcp.md) and [chat-completions API](api/openai-compat.md) for scopes,
paging, persistence, limits and environment settings.
