# Answers, retrieval and model profiles

All notebook routes use `/api/v1/notebooks/{nb}`, where `nb` is the registry slug.
Bearer scopes: `read` for searches and listing/detail, `write` for thread mutations,
questions and saved notes. `GET /api/v1/models` requires the owner token;
`GET /api/v1/notebooks/{nb}/models` is the same list for anyone who may read the notebook,
without `reason` (why a profile is unavailable describes the machine). Errors use
`application/problem+json`; provider failures after SSE starts use an `error` event.
OpenAPI contains the exact DTOs. Timestamps are UTC; offsets are **Unicode code
points**, equivalent to Python `text[start:end]`, not JavaScript string indices.

## Models

`GET /api/v1/models` returns:

```json
{"items":[{"name":"codex","provider":"cli","model":"gpt-6-astra","label":"codex","available":true,"reason":null,"streaming":false}],"defaults":{"chat":"codex","fast":"codex"}}
```

If `~/.config/google-lm/models.toml` is absent, copy `models.example.toml` there; otherwise keep the existing file, or set
`GLM_MODELS_FILE`. The file reloads on mtime/size changes. API keys are environment
variable references (`api_key_env`), never notebook data or API output. Profiles
are selected in this order: message `model`, notebook `settings.models.chat` (or
`.fast` for search planning/titles), file defaults, detected available profile.
Without a file, detection includes supported API-key environment variables and
installed `codex`, `claude`, `agy`, and `grok` runners. API model IDs can be changed
in the file without code changes. API readiness checks only for configured keys.
CLI auth probes are cached for 30 seconds and may contact the provider.

Providers:

- `anthropic`: official async SDK, `claude-opus-5-5` by default, adaptive thinking,
  optional effort, usage and refusal/rate-limit/overload handling.
- `openai_compat`: streaming chat completions; `base_url` includes the API prefix
  (usually `/v1`), plus `model` and optional `api_key_env`. Works without a key for
  local endpoints. Usage is retained when the endpoint reports it.
- `cli`: prompts on stdin, fresh private disk directory, reduced environment with
  no `LD_LIBRARY_PATH`, timeout and whole-process-group cancellation. Codex uses
  `~/.local/bin/codex` in preference to PATH, rejects `/usr/local/bin/codex`, ignores
  user config/rules, uses a read-only sandbox and ephemeral sessions. It emits
  completed answer items rather than token deltas, hence `streaming:false`.
  Claude uses `--safe-mode --restricted`, disables tools/MCP/customizations and
  session persistence while retaining local OAuth login (`--bare` disables OAuth). Grok disables
  tools, subagents and web tools. Grok and agy may retain sessions.
  Without a configured `AGY_LLM_GATEWAY_API_KEY`, agy checks subscription readiness
  using `agy usage --json` without generating a reply. This does not guarantee
  remaining quota or access to a particular model. CLI discovery uses
  `gemini-4-carbon-low`. Set the profile's `model` to an ID from `agy models`.
  Each agy request sends one user message over stream-json stdin to a sandboxed
  embedded server with slash expansion disabled. Its temporary Markdown agent
  excludes default components, inherited customizations and MCP, with an empty
  tool list. Plan mode alone has no effect with slash expansion disabled.
  Only agent response deltas or a successful result's fallback text are shown.
- `fake`: deterministic test fixture; `behavior` accepts `normal`, `invalid`,
  `uncited`, or `error`; `delay` adds delay between deltas. No external calls.

Process settings (own settings classes, `GLM_` prefix):

| Variable | Default | Meaning |
| --- | --- | --- |
| `GLM_MODELS_FILE` | `~/.config/google-lm/models.toml` | Model profiles |
| `GLM_MODEL_TIMEOUT` | 180 seconds | Provider generation deadline |
| `GLM_CLI_TEMP_DIR` | `~/.cache/google-lm/cli-tmp` | Disk scratch, removed per call |
| `GLM_ANSWER_BILINGUAL_PREVIEW` | `false` (off) | [Preview: bilingual retrieval planning](../EVALUATION.md#preview-bilingual-retrieval-planning) uses question prose and mixed-source signals. Set it for both service and worker. |
| `GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY` | `false` (off) | Preview option to translate eligible first turns without rewriting the original query. Requires `GLM_ANSWER_BILINGUAL_PREVIEW=true`. |
| `GLM_ANSWER_EXPANSION_TIMEOUT` | 8 seconds | Deadline for query expansion. On failure the original query is used. |
| `GLM_ANSWER_PROGRESS_INTERVAL` | 2 seconds | Writing progress updates until the first visible text |
| `GLM_ANSWER_RECOVERY_MARGIN` | 60 seconds | Additional lifetime allowance for planning, retrieval and cleanup before age recovery |
| `GLM_ANSWER_CONCURRENCY` | 2 | Simultaneous generations per service process |
| `GLM_ANSWER_CONTEXT_TOKENS` | 12000 | Retrieval passage budget |
| `GLM_ANSWER_FULL_THRESHOLD` | 40000 | Auto-mode full-context threshold |
| `GLM_ANSWER_FULL_MAX_TOKENS` | 100000 | Full-context safety ceiling, labels included |
| `GLM_ANSWER_HISTORY_TOKENS` | 8000 | Prior conversation budget |
| `GLM_ANSWER_MAX_OUTPUT_TOKENS` | 4096 | Answer generation budget |
| `GLM_ANSWER_SEARCH_K` | 12 | Retrieval candidates sent to context selection |

Notebook `settings.answers.full_threshold_tokens` overrides the auto threshold.
The foundation's token estimator budgets prompts. Missing stored chunk token
counts use a conservative character-count upper bound for the initial auto/full
size check. Full mode fails explicitly rather than silently dropping chunks above
its ceiling. Retrieval mode includes whole chunks within its budget.

For cited Markdown chat, the profile's optional `max_input_tokens` applies
to each writer attempt. The check runs before building the writer and again
before sending any replacement prompt. It includes client preferences,
retained history and the complete question and passage payload. The estimator
adds two fixed slots and rounds up once per separately sent text.

- Anthropic and OpenAI-compatible HTTP requests count the system text once
  and each conversation message separately, with its role, a newline and its
  content as one unit.
- Codex and agy count one standard input string, including the system text
  and the separator before the user turn.
- Claude and Grok count the separate system text and standard input once
  each. Claude's system text includes the required reply rule.
- For every CLI runner, standard input includes the history headings and
  turn labels when there is history. A single user turn has no role label.

Equality fits. An over-limit attempt fails with `model_input_too_large`
without sending that prompt. The failed message stores no draft text or
citations. Fast planning and retrieval may already have run. This estimate
is not the provider's tokenizer and cannot guarantee that the request fits
the provider's combined context window.

The writer receives the smaller of `GLM_ANSWER_MAX_OUTPUT_TOKENS` and the
profile's `max_output_tokens` when configured. The API adapters pass that
output limit to the provider. CLI runners manage their own generation limits.
These two budgets are independent. Pages use their own composer.

## Search

`POST /search`:

```json
{"query":"太陽能板的缺點？","k":10,"mode":"hybrid","source_ids":null,"kinds":null,"include_derived":true,"include_curated":false,"expand_neighbors":0,"expand":false}
```

`k` is 1–100; `mode` is `hybrid`, `vector`, or `text`; neighbor expansion is 0–5.
`expand:true` uses the same query planner as answers. By default search runs once
without a model call. The [bilingual planning Preview](../EVALUATION.md#preview-bilingual-retrieval-planning)
is off by default and requires separate configuration. The response additionally includes
`queries` (every distinct query actually searched), `planning` (null for plain
search, otherwise `{query,translation,status,reason,timing_ms}`), and each hit's
`query_ranks:[{query,rank,score,vector_rank,text_rank}]`. Planning status is
`expanded`, `skipped`, or `fallback`. These are additive fields; citation DTOs are
unchanged.

An omitted/null source filter means all sources; an empty list means none.
Only enabled, nondeleted sources' current chunks qualify. When `include_derived` is `true`
(the default on single-notebook `/search`), all original and derived passages are searched.
When `include_derived` is `false` and `include_curated` is `true`, originals plus approved
derived passages (`sources.approved_version == sources.current_version`) are searched;
when both are `false`, only original passages are searched.

Response:

```json
{"query":"太陽能板的缺點？","mode":"hybrid","hits":[{"chunk":{"id":"…","source_id":"…","version":1,"ordinal":0,"is_current":true,"approved":false,"text":"…","heading_path":null,"page_from":null,"page_to":null,"char_start":0,"char_end":10,"token_estimate":8},"source":{"id":"…","title":"…","kind":"note","provenance":"original","approved":false,"origin_uri":null,"media_type":null},"score":0.0328,"vector_rank":1,"text_rank":1,"passage_text":"…"}],"timing_ms":{"embedding_ms":0,"session_warmup_ms":0,"search_ms":15,"total_ms":30}}
```

Ranking uses reciprocal rank fusion, `1/(60+rank)` per participating branch,
with `max(50, 4*k)` candidates per branch. One statement embeds the ONNX query,
selects both rankings, fuses them and retrieves optional neighbors. Non-Oracle
embedders finish before acquiring the search connection. Active-set metadata is
one separate read. A first retrieval on a physical ONNX session performs one
warm-up call and reports its duration separately; subsequent retrievals reuse it.
`embedding_ms` is application preparation/external embedding time;
`search_ms` includes the in-statement query embedding and ranking. A recoverable
Oracle session failure retries this read-only search once; streamed generation is
never automatically replayed.

If a rebuild removes the captured vector table after switching the active set, search
retries once using the new set. Other missing-table errors are returned as errors.

若重建作業切換目前的嵌入集合後移除搜尋使用的向量表，搜尋會使用新集合重試一次。
其他資料表不存在的錯誤仍會回傳。

When there are two distinct queries, each gets its own complete hybrid ranking
on the **same pooled session**, and each hit contributes its within-query score divided by `60+rank`.
The final score is its strongest contribution plus 0.01 times the other
contribution, so a strong match in one language survives mediocre matches in both. At least `max(50,4*k)` hits per query are considered
before selecting the final `k`. Duplicate queries run only once. Ties use title, origin URI, ordinal, start and
source-version content hash before the passage ID; duplicate or missing titles
therefore retain stable content ordering. `score` is the
final fused score; the legacy top-level vector/text ranks describe the first
query containing that hit, while `query_ranks` preserves every contributing
query's ranks and score. `timing_ms.planning_ms` reports optional planning time
separately from embedding, session warm-up, and search time.

Oracle Text input is never interpreted as user query syntax. At most 64 unique
literal terms are extracted (Latin/Unicode alphanumeric tokens and overlapping
Han bigrams, including astral Han); common question/stop words are removed and
terms over 64 UTF-8 bytes are ignored. Terms are normalized to NFC, and each retained
term's distinct NFD form is also included when it fits. The compiled query is at most
3,900 bytes. Braced literals use Oracle Text ACCUM to
reward multiple matching terms. Compound identifiers also contribute weighted
phrases. Identifier-only queries lead with text matches and skip planning when
there is no conversation history. With no usable terms, `hybrid` falls back to
`vector`, while `text` returns an empty result (`mode: "text"`, `hits: []`). A
usable text query with no matches simply contributes no text hits.

詞彙會正規化為 NFC；若保留詞彙的 NFD 形式不同，且放得進查詢大小限制，也會納入。
使用者輸入的詞彙仍以 64 個 UTF-8 位元組為上限，編譯後的查詢最多為 3,900 位元組。
若查詢沒有可用的文字詞彙，`hybrid` 模式會退回 `vector` 模式，而 `text` 模式則直接回傳空結果（`mode: "text"`、`hits: []`）。

Neighbor context joins adjacent chunks with newlines; it does not download the
entire source version. The hit chunk remains the citation target. Its ranges and
text are unchanged; synthetic neighbor separators have no citation offsets.

### Federated search (`POST /api/v1/search`)

`POST /api/v1/search` (and the global MCP tool `search_notebooks`) searches across
readable notebooks using a standard bearer token (or owner bearer):

```json
{"query":"混合 zh/en question","notebooks":["a","b"],"k":10,"mode":"hybrid","include_derived":false,"include_curated":true}
```

- `query`: non-blank, 1–16000 characters.
- `notebooks`: optional list of up to 64 unique slugs. Omitting `notebooks` selects
  every verified grant with `read` scope except entries marked `federation = "on_request"`.
  Such entries report `status="skipped"` and `reason="on_request"`. Use `scope="all"`
  or name them explicitly to include them. An explicit `[]` selects none. Unknown,
  ungranted, or non-readable slugs are silently omitted without disclosing whether
  they exist. A verified bearer with no `read` grant anywhere receives `403 insufficient_scope`.
- `k`: 1–100 (default 10); `mode`: `hybrid`, `vector`, or `text`.
- `include_derived`: defaults to `false`, and `include_curated` defaults to `true`, so
  federated retrieval returns original sources and approved derived notes while excluding
  unapproved model-written content unless `include_derived:true` is passed.
  Query expansion, source-ID filters, and neighbor expansion are not accepted on
  the global endpoint (unknown fields return `422`).
- Execution runs at most four notebooks at a time, with a 3-second
  per-notebook verification deadline, a 10-second per-notebook retrieval deadline,
  and one shared 30-second whole-request budget covering both verification and
  retrieval. On timeout, disconnect or cancellation, cleanup cancels what is not
  finished and waits for a grace period; a task that does not stop in that time may go on.
  Token usage (`last_used_at`) is recorded only for the selected readable
  grants (none when `selected` is empty or the request fails `403`).
- Results from `ok` notebooks are merged with equal-weight reciprocal local rank
  `fusion_score = round(1 / (60 + local_rank), 10)` (`fusion: {"rule": "notebook_rrf", "constant": 60}`),
  sorted by `(-fusion_score, -hit.score, notebook, source_id, version, char_start, char_end, chunk_id)`.
  This is equal-rank interleaving (breaking equal-rank ties by local `hit.score` before `notebook` slug)
  and is **not** calibrated cross-notebook relevance.
- Each item carries `notebook`, `rank`, `local_rank`, `fusion_score`, the full `hit`
  DTO, and `citation_uri` (`glm://{notebook}/passages/{source_id}/{version}/{char_start}-{char_end}`
  in Unicode code points). `notebooks` reports per-notebook coverage (`{"notebook": slug, "status": "ok", "hits": n}`
  or `{"notebook": slug, "status": "timeout"|"unavailable", "code": "search_timeout"|"notebook_unavailable"|"notebook_configuration_unavailable"|"search_failed"}`),
  `unchecked` counts databases that did not answer during token verification, and
  `partial` is `true` when `unchecked > 0` or any selected notebook timed out or was unavailable.
  See [research](research.md) to answer questions over these results.

If a notebook has a credential configuration error during federated search, its status code
is `notebook_configuration_unavailable`. The search still returns results from the other notebooks.

跨筆記本搜尋遇到憑證設定錯誤時，該筆記本的狀態代碼為
`notebook_configuration_unavailable`；其他筆記本的結果仍會回傳。

## Threads and messages

| Method/path | Request | Response |
| --- | --- | --- |
| `GET /threads` | `limit` (1–200), opaque `cursor` | `{"items":[Thread],"next_cursor":null}`; newest activity first |
| `POST /threads` | `{"title":"optional"}` | `201 Thread` |
| `GET /threads/{id}` | | `Thread` |
| `PATCH /threads/{id}` | `{"title":"…"}` | `Thread` |
| `DELETE /threads/{id}` | | `204` |
| `GET /threads/{id}/messages` | `limit`, `cursor` | `{"items":[Message],"next_cursor":null}`; chronological |
| `POST /threads/{id}/messages` | `{"content":"…","model":null,"source_ids":null,"context_mode":"auto","stream":true}` | SSE, or `200 {"user_message":Message,"assistant_message":Message}` with `stream:false` |
| `POST /ask` | `{"question":"…","model":null,"source_ids":null,"context_mode":"auto","thread_id":null}` | `200 {"thread_id":"…","message":Message}` |
| `POST /messages/{id}/note` | no body | `202 {"source_id":"…","job_id":"…"}` |

`Thread` has `id`, `title`, `created_at`, `updated_at`, `message_count`, and
`last_message_preview`. A new untitled thread receives a title from the first
exchange using the fast profile, falling back to the question's first 80 characters.
A thread allows one active generation, enforced by a database unique index.

`Message` has `id`, `thread_id`, `role`, `content`, `format:"markdown"`, `provenance`
(`"derived"` on every assistant message — stored and unstored, streaming, completed,
failed, or cancelled; omitted on user messages), `status`,
`citations`, `markers`, `evidence`, `support`, `gap`, `suggestions`, `model`, `usage`,
`warnings`, `error`,
and `created_at` (plus additive `warning_details:[{code,detail,marker?}]` when
warnings are present, while `warnings` remains `list[str]`). Roles are `user|assistant`; statuses are
`streaming|completed|failed|cancelled`. `model` contains `profile`, `provider`, and
`model`; `usage` contains nullable `input_tokens` and `output_tokens`. User messages
have null evidence/model/usage. Assistant evidence is `grounded|partial|none` and counts
only `original` citations. Completed assistant messages with at least one citation also
include computed `support`: `"original"` when any citation is `original`, `"curated"` when
none is `original` and at least one is an approved derived note (`approved:true`), and
`"derived"` when all citations are unapproved derived passages (`support` is omitted when
there are no citations). Both Markdown and interactive page answers (`format="page"`) receive
a trailing support notice in `message.content` when no `original` citation supports the answer:
curated-only answers (`support == "curated"`) receive the notice
`"This answer is supported only by approved notes, with no original source evidence."`
(`"這個回答只有已核可的筆記支持，尚無原始來源佐證。"` in Chinese), and derived-only answers
(`support == "derived"`) receive the derived-only notice.
For interactive pages, the notice is the last paragraph, follows the answer's language,
and counts toward the 65,536-byte draft limit.
For a saved answer, citation `approved` and the computed `support` describe the sources
as they are now: approval requires the cited version to be the source's current approved
version and the source not to have been withdrawn or deleted. The saved citation snapshot
and answer text, including its original notice, are not rewritten when those states change.
`gap_code` (`"insufficient_evidence"` or `"derived_support"`) appears only when
the server supplied the default gap sentence (`"derived_support"` when derived
markers are the only reason an answer is not `grounded`); it is omitted for
model-written gaps and cancelled/failed answers.
Clients translate warning and fallback-gap codes and preserve model-written gap
text. Legacy stored warning `text`/`message` fields are accepted on read and emitted
only as `detail`. The string `warnings` list remains unchanged.

`Citation` has `marker`, `chunk_id`, `source_id`, `source_title`, `source_kind`,
`provenance`, `approved`, `version`, `char_start`, `char_end`, `page_from`, `page_to`,
`heading_path`, `quote`, and `available`. Snapshots have no foreign keys to sources
or chunks, and survive title changes, version changes and purges. Availability is
computed when reading; a deleted source or missing historical chunk yields false.

## Stream and evidence handling

SSE events are ordered:

1. `message.started`: `{user_message, assistant_message}` (empty streaming assistant).
2. `retrieval`: `{mode, query, queries, passages:[{marker,chunk_id,source,heading_path,page_from,preview,score}]}`.
3. `delta`: `{text}`.
4. `message.completed`: `{message}`, or `error`: `{status,code,detail,message}`.
5. On a successful first exchange, `thread.updated`: `{thread:Thread}` after title
   generation, before the stream closes. The answer is persisted and completion
   emitted **before** the title call starts. Title failure uses the question as a
   fallback; a failed title update cannot fail or change the completed answer.
   User-supplied thread titles are preserved.

If notebook credentials become unavailable after streaming starts, the error event has
`status:503` and code `notebook_configuration_unavailable`. A stored failure cannot be
saved until configuration is restored; interrupted-answer recovery handles the unfinished
message afterward. The error detail does not include credential names or paths.

如果串流開始後筆記本憑證變得無法使用，錯誤事件會包含 `status:503` 與代碼
`notebook_configuration_unavailable`。已儲存對話的失敗狀態在設定恢復前無法寫入；
中斷回答復原程序會在之後處理未完成的訊息。錯誤詳細資訊不包含憑證名稱或路徑。

`progress` events are additive; existing event names and payloads are unchanged.
They appear on stage changes:

```text
event: progress
data: {"stage":"planning","elapsed_ms":0}

event: progress
data: {"stage":"searching","elapsed_ms":0}

event: progress
data: {"stage":"writing","elapsed_ms":12000}
```

`elapsed_ms` measures time in that stage. `planning` is emitted only when the fast
model call actually starts, never for a language-gate skip. `searching` precedes
context retrieval. `writing` precedes answer generation and repeats every
`GLM_ANSWER_PROGRESS_INTERVAL` seconds until the first visible text, including for
non-streaming CLI runners and models that think before answering. No titling
progress stage is emitted. Heartbeat comments remain available while waiting,
including title updates. Every turn searches, even if full context is then selected. By default,
a single fast-profile call plans a standalone question and its translation into English
for Chinese questions, or Traditional Chinese (Taiwan usage) for other questions.
The planner receives recent conversation as data and preserves identifiers,
names, codes and quoted literals. Strict JSON is validated for shape, language,
and recognisable literal preservation. Point the `fast` slot at a quick model:
planning spends at most eight seconds (`GLM_ANSWER_EXPANSION_TIMEOUT`) before
falling back to searching the original question. A slow fast-slot model can add
that entire delay on eligible turns; model listing does not run latency probes. On timeout, provider error or unusable
output, it searches the **original question**; planning never fails the answer.

Planning runs when there is history, or when the selected sources are not all in
the question's language. Identifier-only first turns skip planning. By default,
a source-level aggregate reads `metadata.han_ratio`:
0–0.10 is non-Chinese, 0.50–1 is Chinese; intermediate, missing and invalid
values are unknown. Unknown sources can benefit from translation. The aggregate
respects the source/kind/provenance/enabled/deleted filters and current versions,
counts sources rather than chunks, and is cached for 30 seconds per notebook and
filter combination (128 entries maximum). Local job/schema notifications invalidate
matching entries, so a newly ingested source updates the decision. Changes from
other processes can take 30 seconds to affect the decision. No sources means no useful translation call. Older
sources without the metadata remain searchable and are conservatively unknown.

The [bilingual planning Preview](../EVALUATION.md#preview-bilingual-retrieval-planning)
is off by default. When enabled, it checks explicit source selections on each decision. A mixed-prose marker prevents
a source from counting as monolingual. When translation-only mode (also off by default) is on,
Fast returns one line on eligible first turns. Follow-ups still use JSON.

The prompt puts numbered passages before the latest question, labels provenance,
and treats passages, titles and earlier turns as untrusted content. Original
passages precede derived passages. Evidence, gap, supporting `quotes`, and up to
three suggestions come from a hidden `<glm-meta>` JSON trailer ending with
`</glm-meta>` in the same answer call. Both delimiters are on one line each.

`content` holds the model's text as written: surrounding whitespace is removed,
except the indent of an answer that begins with an indented code block, and a
curated-only or derived-only notice may be appended at the end. A marker may be
written with leading zeros (`[01]` stays `[01]`). `citations` carry the number,
and `markers` gives that number and the place of the characters as written.
`markers` is `[{marker,start,end}]`, computed when the message is serialized and
never stored: every occurrence `find_markers` finds in `content` for a marker
that has a citation, in Unicode code points, in text order. The list is empty
when there are none. Each `delta` streams the model's text, withholding the
metadata trailer and any suffix that could begin its `<glm-meta>` delimiter.
Leading/trailing whitespace and unfinished citation markers can appear in
deltas; finalization can trim whitespace or remove an unfinished marker from
an interrupted answer. Accumulated deltas need not be a prefix of the final
`content`. Clients must replace accumulated deltas with the completed message and
place each citation at the spans in `markers`. A client may place citations
provisionally while a stream is still running; the completed message replaces
that placement. `[n]` is a citation only when a citation with marker `n` exists
outside code, links, escapes, and table cells; every other bracketed number
stays in the text, counts for nothing, and an out-of-range or invalid one
records a warning during finalization. Valid markers receive immutable quote
snapshots. For every cited marker,
model-supplied `quotes:[{marker,quote}]` must match that passage's
`citation_target`: exact substring first, then canonical Unicode normalisation
(NFD) and whitespace-insensitive matching mapped back to stored code-point
offsets. Neighbor context never qualifies. Unmatched or malformed quotes are
ignored and recorded in the private retrieval trace's `warnings`. The single
citation per marker spans the support of every sentence that uses its marker:
when one sentence uses the marker, its verified quotes decide the range (or, if
no quote verifies, conservative lexical sentence matching or the whole chunk);
when more than one sentence uses the marker, the range spans all verified
quotes together with the lexical sentence match (or the whole chunk when the
match is not clear) for each of those sentences. Its stored `quote` is always
the actual stored text of that range, including original whitespace. An answer
is marked `grounded` only when every substantive sentence carries the marker of
an original passage and no derived marker (even alongside an original marker),
the model itself claimed `grounded`, and no validation warning was raised;
evidence is downgraded for missing original citations, derived markers,
uncited substantive prose, invalid markers or missing metadata. The server
proves that a quote stands in the cited passage; it does not prove that the
passage supports the sentence (traceability and citation coverage, not a
semantic entailment proof).

For completed cited Markdown answers, the private retrieval trace also records
`citation_quote_attribution`: each marker's individual matched source spans
and whether each is unique within the cited passage, or a heuristic marker
with no explicit spans. Older traces may lack the field. These spans are
reported separately and do not narrow or otherwise change the click target.

Disconnects stop the provider and save partial text as `cancelled` in a short,
shielded transaction. This applies during planning, retrieval and generation.
A finished answer stays finished: a disconnect during title generation abandons
the title only. The message stays `completed`, the private trace records
`title: {"status": "abandoned"}`, and the thread keeps its provisional title (it is
not retried on a later exchange). A title-provider error still cannot fail the
completed answer. Provider failures save partial text as `failed`. No pooled
connection/transaction spans a model call.

What a client may rely on for each final status of an assistant message:

| `status` | `content` | `citations` | `evidence`, `gap`, `suggestions` | `warnings` |
| --- | --- | --- | --- | --- |
| `completed` | the model's text as written, plus a notice when one is appended | one per valid marker, quote verified or narrowed | the verdict on the complete answer (`grounded`/`partial`/`none`; `gap` unless grounded) | anything validation found, including missing metadata |
| `cancelled` | the text written before the stop (empty if stopped while planning or searching), an unfinished trailing marker removed | only for complete markers that name a passage | `null`, `null`, `[]` — nothing judged a complete answer | only real findings (an invalid marker number, a truncation); never "missing metadata" |
| `failed` | as `cancelled`, plus `error: {code, detail}` | as `cancelled` | as `cancelled` | as `cancelled` |

A message closed by age recovery (`error.code: "interrupted"`) keeps what was stored
before the process stopped.

SSE runs each event iterator in one owned task, preserving timeout scopes across
deltas. It closes the iterator once and joins its cleanup on disconnect; repeated
response-task cancellations cannot cancel that cleanup again. Cleanup has a
five-second grace; answer cancellation persistence has a three-second deadline.
If the database is unavailable and persistence cannot finish, age recovery below
closes the abandoned streaming record when the database is reachable again.

Registry sessions guard driver I/O against task cancellation. They send a driver
break and join the call before discarding the session, preserving protocol futures
while packets arrive. Cancellation, block timeouts, abandoned generators and
uncaught driver errors discard sessions. Returning/dropping a session is shielded;
a failed or stalled cleanup retires the pool so later work gets a new one.

At service startup and when thread messages are read, expired `streaming` messages
become `failed` with `error.code:"interrupted"` and a plain retry explanation.
Each writer stores its own lifetime (`GLM_MODEL_TIMEOUT` plus
`GLM_ANSWER_RECOVERY_MARGIN`) with the message; recovery compares that age in Oracle,
not the presence of a local process. Fresh messages from another API process stay
open, including writers configured with a longer limit. Legacy records use the
current configured limit. Generation itself has a matching overall deadline with
five seconds reserved for cleanup, and late writers cannot overwrite recovered
failures. No heartbeat transaction is held during generation.

Saving a note preserves the answer and citation list in a UTF-8 Markdown BLOB,
creates a pending `kind=note`, `provenance=derived` source, and enqueues
`source.ingest:{source_id}:{sha256}`. The ingestion worker supplies that job handler.

## Extending the answer path

Every answer — the web application's, MCP `ask`, OpenAI-compatible completions —
runs through `Answers.events(prepared)`. What must be identical for every answer is
written there once: the limit on concurrent generations, the overall deadline,
planning (and its language gate), retrieval, stage `progress` events, the model
stream in an owned task (`StreamPump`), persistence of `completed` / `failed` /
`cancelled` within bounded, shielded clean-up, and age recovery.

`Answers.prepare_exchange(slug, thread_id, request, *, history, instructions, kind,
hooks, auto_title)` prepares one exchange (`prepare(slug, thread_id, request)` is the
stored-thread shorthand):

- `thread_id=None` — an **unstored** exchange: nothing is written to `messages`;
  `message.started` carries in-memory messages with an empty `thread_id`. With a
  thread, the exchange is stored as before.
- `history` — conversation supplied by the caller (`list[Turn]`). For an unstored
  exchange it is the whole context; for a stored thread it takes precedence over the
  stored history when present (a hook may import it into an empty thread).
- `instructions` — caller instructions; the default kind appends them below the
  notebook's rules as "Additional client preferences (subordinate to all rules
  above)". They refine style, never the evidence policy.
- `hooks` — `ExchangeHooks` with `opening(conn, prepared)` (runs in the opening
  transaction after the thread is locked idle, before history is read) and
  `closing(conn, prepared, message)`
  (after the message is saved as completed, failed or cancelled), both inside the
  service's own short transactions. MCP uses them for its thread lock, imported
  history, audit entry and derived label.
- `auto_title` — title a new stored thread with the fast model (default true).
- `kind` — the **plug point** (`glm/answer/kinds.py`): a factory
  `kind(prepared) -> Composer`. The ordinary cited Markdown answer, `CitedMarkdown`,
  is the default implementation of it, not a special case beside it.

A `Composer` owns everything that differs per kind of answer, and the service calls
it in this order:

1. `system()` and `payload(passages)` — the system prompt and the last user turn
   (after the history window) once retrieval has chosen the passages. A kind that
   needs an alias per passage builds it here. `context_events()` then returns any
   extra context events (for example `page.context` with aliases), emitted before
   generation. The default returns an empty list, preserving the REST event contract.
2. `feed(text) -> str` for every model delta: the text to append and stream as a
   `delta` (return "" to withhold); `flush()` when a generation ends.
3. `after(message, attempt) -> Retry | None` after each complete generation. Return
   `Retry(turns, system=None, events=[...])` to ask for a corrected draft: the
   `events` are emitted between the attempts and the next generation runs inside the
   same model deadline. `after` also validates the final draft; its retry request is
   ignored after `MAX_GENERATIONS` (3). Asynchronous validation stays inside that deadline.
4. `finish(message) -> warnings` — final shaping of text and citations (the default
   validates markers and judges evidence); the warnings go to the private trace.
5. `abandon(message) -> warnings | None` — instead of 3–4 when the answer fails or is
   cancelled at any stage (possibly before `payload`): shape the partial text. The
   default keeps the text written so far and its complete, valid citations, and
   stores no evidence verdict (see the table above). This also applies if `finish`
   has already validated the draft but the final save fails or is cancelled.
   Cleanup can itself be interrupted, so `abandon` must be repeatable without
   duplicating citations or warnings.

A kind may set further fields on the message in `finish` (they are stored by the
service's normal `chat.finish`). Page answers (`glm/pages/service.py`) still carry
their own copy of the generation stage; moving them onto this plug point is the next
round of that feature.

## Storage and CLI

Migration `020_answers.sql` creates `threads`, `messages`, `message_citations`, and
`retrieval_traces`. Apply migrations before serving an existing notebook. The
private audit trace is accessible to later server features through
`glm.store.chat.get_trace(conn, message_id)`; it includes asked/rewritten queries,
every executed query, the plan/fallback reason, mode/parameters, hits with per-query
ranks, selected chunk IDs, verified-quote warnings, timings, profile and usage.
`stages_ms` adds `planning`, `search` (the complete context-selection stage),
`first_text` (elapsed since starting the answer), and `total` (through answer
finalization, normally before title generation). `planning.status` records skipped,
expanded, fallback or cancelled planning. Existing detailed `timing_ms` fields,
`first_text_ms`, and `total_ms` remain available. Unreached stage times are null.
`glm ask --json` adds top-level `planning` and `timing_ms` (the stage timings) to
its existing `{thread_id,message}` output.
Repository writes participate in the caller's transaction.

```sh
glm models list
glm models test codex
glm search my-notebook 'ORA-02014' --mode hybrid -k 5
glm ask my-notebook '太陽能板的缺點？' --model codex
glm ask my-notebook '那它的優點呢？' --thread THREAD_ID --json
```

`make check` includes real Oracle and the marked ONNX evaluation, and excludes
`live` model calls. Run a live check explicitly with
`./dev/test.sh -m live tests/test_models.py::test_live_cli_round_trip`.
The labelled corpus and queries are in `server/tests/answer_data.py`.

The original 40-passage/30-question evaluation reports recall@5, recall@12 and
MRR over the complete 40-passage ranking. Deterministic translations use the fake
model. The opt-in real Codex fast-profile run uses the same labels and deadline:

```sh
./dev/test.sh tests/test_retrieval_eval.py -s
./dev/test.sh -m live tests/test_retrieval_eval.py::test_live_codex_bilingual_recall -s
./dev/test.sh -m live tests/test_models.py::test_live_claude_stream_timing -s
```


Claude replies use a private `<glm-reply/>` start line. The runner removes it and
any preceding noise before yielding text. A short unmarked reply is retried once
within the same generation deadline; two unusable replies fail with
`cli_malformed` without exposing fragments. A sufficiently long unmarked reply is
released unchanged. Usage includes both attempts. Other runners are unaffected.
