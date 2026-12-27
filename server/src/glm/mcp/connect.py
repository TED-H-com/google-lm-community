"""Secret-free connection recipes, shared by HTTP and the CLI."""

import json
import shlex
from urllib.parse import quote

from pydantic import BaseModel


class Recipe(BaseModel):
    client: str
    title: dict[str, str]
    instructions: dict[str, str]
    config: str


class ConnectionHelp(BaseModel):
    notebook: str
    mcp_url: str
    openai_url: str
    recipes: list[Recipe]


def recipes(slug: str, base_url: str, token: str = "<YOUR_NOTEBOOK_TOKEN>") -> ConnectionHelp:
    base = base_url.rstrip("/")
    endpoint = f"{base}/mcp/{quote(slug, safe='')}"
    name = f"glm-{slug}"
    local = json.dumps(
        {
            "mcpServers": {
                name: {"command": "glm", "args": ["mcp", "--notebook", slug, "--read-only"]}
            }
        },
        indent=2,
        ensure_ascii=False,
    )
    cursor = json.dumps(
        {"mcpServers": {name: {"url": endpoint, "headers": {"Authorization": f"Bearer {token}"}}}},
        indent=2,
        ensure_ascii=False,
    )
    codex = (
        f"[mcp_servers.{json.dumps(name)}]\nurl = {json.dumps(endpoint)}\n"
        'bearer_token_env_var = "GLM_NOTEBOOK_TOKEN"'
    )
    command = shlex.join(
        [
            "claude",
            "mcp",
            "add",
            "--transport",
            "http",
            name,
            endpoint,
            "--header",
            f"Authorization: Bearer {token}",
        ]
    )
    payload = json.dumps(
        {
            "model": slug,
            "messages": [{"role": "user", "content": "What does this notebook cover?"}],
        },
        ensure_ascii=False,
    )
    curl = " \\\n".join(
        [
            f"curl {shlex.quote(base + '/v1/chat/completions')}",
            f"  -H {shlex.quote('Authorization: Bearer ' + token)}",
            "  -H 'Content-Type: application/json'",
            f"  -d {shlex.quote(payload)}",
        ]
    )

    data = [
        (
            "claude-code",
            "Claude Code",
            "Claude Code",
            "Run in a terminal. Replace the token placeholder with a notebook token.",
            "在終端機執行。將權杖預留文字換成筆記本權杖。",
            command,
        ),
        (
            "claude-desktop",
            "Claude Desktop",
            "Claude Desktop",
            (
                "Merge into claude_desktop_config.json on the machine with glm and the "
                "local database registry. This recipe is read-only and uses stdio."
            ),
            "在已安裝 glm 與本機資料庫連線設定的電腦上，"
            "合併至 claude_desktop_config.json。此設定使用 stdio，僅供讀取。",
            local,
        ),
        (
            "cursor",
            "Cursor",
            "Cursor",
            "Merge into .cursor/mcp.json and replace the token placeholder.",
            "合併至 .cursor/mcp.json，並替換權杖預留文字。",
            cursor,
        ),
        (
            "codex",
            "Codex",
            "Codex",
            (
                "Merge into ~/.codex/config.toml. Set GLM_NOTEBOOK_TOKEN in the environment "
                "before launching Codex."
            ),
            "合併至 ~/.codex/config.toml。啟動 Codex 前，請在環境變數 "
            "GLM_NOTEBOOK_TOKEN 設定權杖。",
            codex,
        ),
        (
            "joplin",
            "Joplin assistant",
            "Joplin 助理",
            (
                "In Settings → AI, enable AI and choose OpenAI-compatible. Enable remote "
                "providers if requested. The Responses request returns 404 so Joplin uses "
                "chat completions."
            ),
            "在「設定 → AI」啟用 AI，選擇 OpenAI 相容提供者。如有提示，請允許遠端提供者。"
            "Responses 請求會回傳 404，Joplin 會改用聊天完成端點。",
            f"Provider: OpenAI-compatible\nBase URL: {base}/v1\nAPI key: {token}\nModel: {slug}",
        ),
        (
            "curl",
            "curl",
            "curl",
            "Send one question; answers include citations and a compact source list.",
            "傳送一個問題；回答會附上引用與精簡的來源清單。",
            curl,
        ),
    ]
    return ConnectionHelp(
        notebook=slug,
        mcp_url=endpoint,
        openai_url=base + "/v1",
        recipes=[
            Recipe(
                client=key,
                title={"en": en, "zh-Hant": zh},
                instructions={"en": help_en, "zh-Hant": help_zh},
                config=config,
            )
            for key, en, zh, help_en, help_zh, config in data
        ],
    )
