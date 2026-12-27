# Notebook chat completions

Set the client's base URL to `https://YOUR_SERVER/v1`, its API key to a notebook
read token, and its model to the notebook slug. `glm serve` exposes:

- `GET /v1/models`: OpenAI list shape; one notebook model plus `slug:profile` for
  every configured profile, each with `glm_available: true`, for each verified grant
  that includes the `read` scope (write-only or Joplin-only grants are omitted from
  `/v1/models` and receive `403` on `/v1/chat/completions`). Profiles are projected
  without provider credentials. A readable notebook the caller may see that is not
  ready now (database needs a migration, is stopped, does not answer) is **listed** —
  slug only — with `glm_available: false`, `glm_state` and `glm_reason` (the sentence of
  `docs/api/mcp.md`, "Notebooks that are not ready"), so a client that shows models
  can say why it cannot be used. When the token has at least one readable grant,
  a top-level `glm_notice` counts other notebooks where verification could not finish.
  Notebooks are checked in parallel,
  each within `GLM_MCP_PROBE_SECONDS` and a 30-second whole-request deadline; token
  usage (`last_used_at`) is recorded only for the readable grants listed by `/v1/models`
  (and on `/v1/chat/completions` only for the target notebook after `read` and any
  required `write` scope checks pass).
- `POST /v1/chat/completions`: standard non-streaming and SSE chunk shapes.
- `POST /v1/responses`: deliberately 404, enabling Joplin's documented fallback.

Responses have `chatcmpl-…` IDs, Unix creation time, model, choices and usage.
Streaming uses `data:` frames and `[DONE]`, a role chunk, text chunks as the model
writes them, the closing text (evidence line and Sources list), a stop chunk carrying
the `glm_*` fields, and an optional final empty-choices usage chunk when
`stream_options.include_usage=true`. Token counts unavailable from a provider
are null, never invented. Route errors use `{ "error": { "message", "type", "param",
"code" } }`; the publisher gate's 403 uses `application/problem+json`. Route errors include authentication 401, scope 403, a model or thread unknown to a verified
caller 404, malformed request 400, an oversized body 413, busy thread 409 and
unavailable provider/database 503. On `POST /v1/chat/completions` the checks run in this order:

1. The publisher gate refuses a publisher credential, and a request with more than one `Authorization` header, with 403.
2. A header whose scheme is not Bearer, compared without regard to case, is refused with 401 before the body is read.
3. The body: 413 above the size limit, and 400 `invalid_request` when it is malformed.
4. The credential: 401 when it is not valid, including when the model is unknown.

Step 2 does not apply when authentication is turned off. A notebook that is not ready
answers 503 with code
`notebook_<state>` and a sentence such as "Notebook `local` needs a database
migration: run `glm db migrate local`." (`Retry-After` for transient states), never
404.

A notebook token that cannot be verified gets `401 unauthorized`, including when
configuration is missing or Oracle sessions are exhausted. Missing or malformed
credentials do not open a database session. Chat checks `read` and, for a saved
conversation, `write` before probing readiness. A missing scope gives
`403 insufficient_scope`. Once the owner or a scoped token is authenticated, chat
reports `503 notebook_configuration_unavailable` without a retry hint or
`503 database_unreachable` with `Retry-After: 30` for a session limit. A closed
restore fence reports `notebook_needs_migration` without a retry hint.

For a notebook that needs migration, MCP and OpenAI-compatible chat use `notebook_*`
availability codes (`503 notebook_needs_migration`, with advice to run `glm db migrate SLUG`),
while the browser API under `/api/v1` uses `database_*` state codes for the owner
(`409 database_needs_migration`). Other application and model errors shared by these
interfaces carry the same public code and message.

筆記本需要遷移時，MCP 與 OpenAI 相容聊天介面使用 `notebook_*` 可用性代碼，回傳
`503 notebook_needs_migration` 並提示執行 `glm db migrate SLUG`。瀏覽器的 `/api/v1`
則以 `database_*` 狀態代碼向擁有者回報 `409 database_needs_migration`。
各介面共用的其他應用程式與模型錯誤，公開代碼和訊息相同。

On `GET /v1/models`, an owner sees `glm_state: configuration_unavailable` for a
misconfigured notebook. A token with no verified grant receives `401`. If grants
verify but none has `read`, the response is `200 {"object":"list","data":[]}`
without `glm_notice` or `Retry-After`. The server skips every grant without `read`
before probing or caching readiness. Such grants never enter the listing or its
counts and never update `last_used_at`. If a readable notebook (or any notebook
for the owner) hits the session limit and no notebook is ready, the response is
`503 database_unreachable` with `Retry-After: 30`.
If a token has at least one readable grant and other notebooks could not finish
verification, `glm_notice` reports how many without naming them.

即使因設定缺漏或連線已滿而無法驗證筆記本權杖，仍回傳 `401`。聊天需要 `read`，
儲存對話另需 `write`，權限不足時會在檢查筆記本狀態前回傳 `403`。通過驗證與權限
檢查後，設定無法使用會回傳 `503 notebook_configuration_unavailable`，不附重試提示。
連線已滿則回傳 `503 database_unreachable` 與 `Retry-After: 30`。

在 `GET /v1/models` 中，擁有者能看到設定錯誤。若無任何授權通過驗證，會回傳 `401`。
若有授權通過驗證，但都沒有 `read` 權限，會回傳 `200 {"object":"list","data":[]}`，
不含 `glm_notice` 或 `Retry-After`。沒有 `read` 權限的筆記本不會列出或計入總數，
伺服器不會探測或快取其狀態，也不會更新 `last_used_at`。至少有一本可讀時，
`glm_notice` 才會匿名統計其他無法完成驗證的筆記本。若可讀的筆記本（擁有者則為任一本）
連線已滿，且沒有可用的筆記本，會回傳 `503 database_unreachable` 與 `Retry-After: 30`。

The assistant `content` is the model's text as written. A marker may be written
with leading zeros (`[01]` stays `[01]`). `glm_citations` carries the number.
On the notebook message, `citations` carries that number and `markers` gives
the number and the place of each occurrence (`docs/api/answers.md`). The stream is that text:
each content chunk is a piece of it. An unfinished `[` with digits at the end
is held until it closes, and whitespace the finished answer would trim is held
until more text follows. What has been sent is a prefix of the final `content`.
The curated-only or derived-only notice, the evidence line, and the Sources
list follow the model's text; verified quotes stay in `glm_citations`.
The non-streamed response is the same text. Heartbeat comments keep the connection alive
while nothing arrives. Closing the HTTP response cancels generation at any stage
(planning, retrieval, writing), including non-streaming requests; a persisted
exchange is then stored as `cancelled`. A failed stream emits an error data frame
followed by `[DONE]`. The provider has the configured model timeout and shared
generation cap: completions run through the same answer service as the web
application.

If notebook credentials become unavailable during a completion, its error response or
streamed error frame uses `notebook_configuration_unavailable` without credential names
or paths. If the failure cannot be saved, interrupted-answer recovery handles the
unfinished stored message after configuration is restored.

若完成請求進行期間筆記本憑證變得無法使用，錯誤回應或串流錯誤框架會使用
`notebook_configuration_unavailable`，不包含憑證名稱或路徑。若無法儲存失敗狀態，
中斷回答復原程序會在設定恢復後處理未完成的已儲存訊息。

## Messages, history and persistence

The last user message is the question. Earlier user/assistant messages are
bounded conversation context (100 messages, 256000 total characters; latest question and
combined system/developer instructions each at most 16000 characters). String content and text content-parts are accepted.
System/developer messages become additional preferences subordinate to the
notebook's citation and Taiwan Traditional Chinese rules. Client history and
preferences are not independent evidence.

By default there are no thread/message/audit writes. To persist, send a stable
`user` value (use a **conversation ID**, not a global person ID) and a token with
both read and write. The first call binds a thread to the hash of credential
identity + user within this notebook; later calls continue it. Initial client
history is saved once and all assistant messages carry derived provenance.

A saved response returns `X-GLM-Thread`. Pass that value as a request header to
continue without `user`. The header accepts only an existing external thread
owned by that credential. Client-supplied history takes precedence when present;
otherwise the stored history is used. No identifiers point to another database.
The binding lives in `mcp_threads` (migration 040), with a cascading thread foreign
key. `openai.thread` and `mcp.answer` are the associated audit actions.

The endpoint supplies its own notebook context and never executes client tools.
A client may send an optional tools array (as Joplin does); no tool_calls are
returned. Text-only chat is supported; image inputs and tool-result roles return
400. `n` must be 1. Common temperature/max-token hints are accepted for client
compatibility; model-profile and answer settings govern actual generation.

## Citations and utility tasks

The visible content retains each marker as the model wrote it, including leading
zeros, and ends with a compact Sources list. A source line is numbered with the
citation's marker (`[1]` when the text was written `[01]` or `[1]`) and gives the
source title, heading/page if available, version, character range and provenance/curation
label (`(original)` for original sources, `(curated)` for approved derived notes, and
`(derived)` for unapproved derived material).
When `GLM_PUBLIC_URL` is set, titles link to the web application's passage address
`/n/{slug}/passage?source=…&version=…&start=…&end=…` (code points; it survives
reprocessing, unlike a passage id).
Non-grounded answers also state evidence and gap in one line.

Vendor extensions on the assistant message (and final streaming delta) are
`glm_citations`, `glm_evidence`, `glm_support` (present when `support` is non-null:
`"original"`, `"curated"`, or `"derived"`), `glm_gap`, `glm_provenance="derived"`.
Each citation has marker, chunk/source IDs, source title/kind, provenance, `approved`,
version, `char_start/end`, heading/page and quote.
For a saved answer, `approved` and `glm_support` reflect the current source state;
the answer text and stored citation snapshots remain unchanged.

Conservative English and Traditional Chinese utility detection recognizes
explicit title/tag/keyword/follow-up tasks about a conversation or supplied text.
It examines system instructions and the latest user message, not earlier history.
These requests go directly through `Profiles.resolve(slot="fast")` and the
provider-neutral model interface, skip retrieval entirely, and ignore persistence
identifiers. Other requests use notebook retrieval. This is a heuristic; unusual
background prompts may require additional signatures.

## Joplin desktop settings

Under Settings → AI:

```text
Enable AI: on
Provider: OpenAI-compatible
Base URL: https://YOUR_SERVER/v1
API key: YOUR_NOTEBOOK_READ_TOKEN
Model: YOUR_NOTEBOOK_SLUG
```

Enable “Allow remote AI providers” for a public server. The model is a free-text
field. Joplin first posts to `/v1/responses`, receives 404, then posts to
`/v1/chat/completions` with `stream:false`; this exact fallback sequence is covered
by the real-Oracle integration test. No Joplin changes or model-name discovery are
needed. These settings are also returned in English and Traditional Chinese by
connection help.
