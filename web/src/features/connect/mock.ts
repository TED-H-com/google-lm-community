import { http, HttpResponse } from "msw";
import { mockRoot } from "../../mocks/helpers";
import { citation, quote, sourceId } from "../../mocks/data";
import type { ConnectionHelp } from "./api";
export const scope = "feature";
export function connectionFixture(nb: string): ConnectionHelp {
  const base = "https://notebooks.example";
  const token = "<YOUR_NOTEBOOK_TOKEN>";
  const url = `${base}/mcp/${nb}`;
  const configs: Record<string, string> = {
    "claude-code": `claude mcp add --transport http glm-${nb} ${url} --header 'Authorization: Bearer ${token}'`,
    "claude-desktop": JSON.stringify(
      {
        mcpServers: {
          [`glm-${nb}`]: {
            command: "glm",
            args: ["mcp", "--notebook", nb, "--read-only"],
          },
        },
      },
      null,
      2,
    ),
    cursor: JSON.stringify(
      {
        mcpServers: {
          [`glm-${nb}`]: { url, headers: { Authorization: `Bearer ${token}` } },
        },
      },
      null,
      2,
    ),
    codex: `[mcp_servers."glm-${nb}"]\nurl = "${url}"\nbearer_token_env_var = "GLM_NOTEBOOK_TOKEN"`,
    joplin: `Provider: OpenAI-compatible\nBase URL: ${base}/v1\nAPI key: ${token}\nModel: ${nb}`,
    curl: `curl '${base}/v1/chat/completions' \\\n  -H 'Authorization: Bearer ${token}' \\\n  -H 'Content-Type: application/json' \\\n  -d '{"model":"${nb}","messages":[{"role":"user","content":"What does this notebook cover?"}]}'`,
  };
  const text = [
    [
      "claude-code",
      "Claude Code",
      "Claude Code",
      "Run in a terminal. Replace the token placeholder with a notebook token.",
      "在終端機執行。將權杖預留文字換成筆記本權杖。",
    ],
    [
      "claude-desktop",
      "Claude Desktop",
      "Claude Desktop",
      "Merge into claude_desktop_config.json on the machine with glm and the local database registry. This recipe is read-only and uses stdio.",
      "在已安裝 glm 與本機資料庫連線設定的電腦上，合併至 claude_desktop_config.json。此設定使用 stdio，僅供讀取。",
    ],
    [
      "cursor",
      "Cursor",
      "Cursor",
      "Merge into .cursor/mcp.json and replace the token placeholder.",
      "合併至 .cursor/mcp.json，並替換權杖預留文字。",
    ],
    [
      "codex",
      "Codex",
      "Codex",
      "Merge into ~/.codex/config.toml. Set GLM_NOTEBOOK_TOKEN in the environment before launching Codex.",
      "合併至 ~/.codex/config.toml。啟動 Codex 前，請在環境變數 GLM_NOTEBOOK_TOKEN 設定權杖。",
    ],
    [
      "joplin",
      "Joplin assistant",
      "Joplin 助理",
      "In Settings → AI, enable AI and choose OpenAI-compatible. Enable remote providers if requested. The Responses request returns 404 so Joplin uses chat completions.",
      "在「設定 → AI」啟用 AI，選擇 OpenAI 相容提供者。如有提示，請允許遠端提供者。Responses 請求會回傳 404，Joplin 會改用聊天完成端點。",
    ],
    [
      "curl",
      "curl",
      "curl",
      "Send one question; answers include citations and a compact source list.",
      "傳送一個問題；回答會附上引用與精簡的來源清單。",
    ],
  ];
  return {
    notebook: nb,
    mcp_url: url,
    openai_url: `${base}/v1`,
    recipes: text.map(([client, en, zh, helpEn, helpZh]) => ({
      client,
      title: { en, "zh-Hant": zh },
      instructions: { en: helpEn, "zh-Hant": helpZh },
      config: configs[client],
    })),
  };
}
export const handlers = [
  http.get(`${mockRoot}/notebooks/:nb/connect`, ({ params }) =>
    HttpResponse.json(connectionFixture(String(params.nb))),
  ),
  http.get(`${mockRoot}/notebooks/:nb/connect/passages/:id`, ({ params }) =>
    HttpResponse.json({
      passages: [
        {
          id: params.id,
          source_id: sourceId,
          source_title: citation.source_title,
          provenance: "original",
          version: citation.version,
          char_start: citation.char_start,
          char_end: citation.char_end,
          heading_path: citation.heading_path,
          page_from: citation.page_from,
          text: quote,
        },
      ],
    }),
  ),
];
