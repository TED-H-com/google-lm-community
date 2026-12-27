# Page answers

All paths below use `/api/v1/notebooks/{nb}`. Standard bearer/cookie authentication,
notebook isolation, pagination and problem responses apply. No new scopes or jobs.

## Generation

`POST /ask` accepts `format: "markdown" | "page" | "auto"` (default `markdown`).
`POST /threads/{thread_id}/messages` accepts the same field; `stream: true` uses
SSE. Page generation shares the process's `Answers` concurrency limit, retrieval,
thread history, evidence validator, suggestions, citation snapshots and errors.
Auto uses the fast model to choose a layout, falling back to Markdown on an
unavailable renderer or unsuccessful decision. Missing Node does not disable chat.

`POST /pages/answers` is the feature-owned composer adapter:

```json
{"question":"Compare the approaches", "format":"page", "stream":true}
```

Optional `thread_id` continues a thread; optional `model` selects a profile.
With `stream: false` the response is the existing Exchange shape
`{user_message, assistant_message}`. Ask returns `{thread_id,message}` as before.
The adapter exists so feature mocks do not intercept the core chat endpoints.

A page stream adds these events to the answer protocol:

- `page.context`: `{page: {lang, renderer_version, aliases}}`, after retrieval.
- `delta`: draft fragments (metadata trailer excluded).
- `page.reset`: `{attempt: 1|2, text:""}` before each correction. Discard the
  previous streamed draft while retaining the last rendered preview until ready.
- `message.completed`: final Message (possibly Markdown fallback).
- `thread.updated`: refreshed Thread after completion.

The initial attempt plus at most two repairs share one generation deadline.
Repair input contains each error's `line`, `component`, `message`, `example`.
The 65,536-byte UTF-8 draft limit is measured after removing trailing newlines
and adding any required support notice. If the final attempt overflows, its
streamed draft is clipped at a UTF-8 boundary before Markdown fallback resolves
citations and adds the notice.
No database connection or transaction is retained while the model or Node runs.

## Stored message and citations

`Message.format` can be `page`. `content` is the draft, never HTML.
`provenance: "derived"` accompanies generated page/fallback answers. `page` contains:

- `renderer_version` (`glm-pages-1`), explicit `lang` (`en` or `zh-TW`),
  `template: "sheet"`, `theme: "workspace"` (reader theme overrides are ephemeral);
- `aliases`: answer-local `P1`, etc. for the aliases cited by the page. Stored
  message metadata keeps only evidence identifiers (`marker`, `source_id`,
  `source_title`, `source_kind`, `version`, Unicode-code-point `char_start`/
  `char_end`, `page_from`, `page_to`, `heading_path`, `provenance`, SHA-256
  `passage_hash`, and `retrieved_range`/`retrieved_hash` for narrowed ranges),
  never a copy of the passage text. When a page is read via `/page-data`,
  downloaded via `/page`, or previewed via `/pages/render`, `hydrate_aliases`
  reads the passage text from `source_versions` in one batched query (falling
  back to the `message_citations` snapshot if a source was deleted). Thread and
  message listings (`/threads`, `/threads/{id}/messages`) omit `page` metadata;
  frames load `/page-data` on demand;
- `warnings`: advisory writing-check results, not hidden rewrites;
- `blocks`: `{key,kind}` for feedback. Key combines panel ID, block kind,
  SHA-256 of whitespace-normalized content and occurrence;
- `correction_rounds`: number of failed renderer attempts before completion.

Markers `[[P1]]` resolve only within this answer's retrieval set. The renderer
numbers citations in first-use order and reuses the number on repeat. Sources
come only from snapshots, never model-authored sources. Quotes and ranges remain
available after source deletion; the application viewer reports unavailability.
Nothing adds page drafts to the independent evidence corpus.

## Reads and downloads (read scope)

- `GET /pages/status`: `available`, `reason`, `renderer_version`, `png_available`,
  `png_reason`. Linux, Node 24+, libseccomp and a built bundle are needed.
- `GET /pages?limit=50&cursor=…`: `{items:[{id,thread_id,title,created_at}],next_cursor}`.
- `GET /messages/{id}/page-data`: complete Message; 409 if not a page or the
  saved renderer version is unsupported.
- `GET /messages/{id}/page?mode=light|dark&theme=workspace|paper`: standalone
  UTF-8 HTML attachment `page-{id}.html`; expanded static footnotes, all quotes,
  escaped original draft, strict CSP header and meta, no-store and nosniff.
- `GET /messages/{id}/page.png`: currently 503 `page_png_unavailable`.
  No headless export process is installed by this feature.

## Preview and feedback (write scope)

`POST /pages/render` accepts `draft`, optional `message_id`, `lang`, `mode`,
`theme`, `template` (`doc` or `sheet`). A saved message ID supplies its authorized
citation map; clients cannot supply arbitrary citation snapshots. Without an ID,
only uncited drafts are previewable. Returns `ok:true` with `html`, `csp`,
`renderer_version`, `warnings`, `blocks`, `used`, `ms`, or `ok:false` with `errors`.
Each error has `line` (1-based), `component`, `message`, `example`. Unavailable
sandbox returns 503 `page_unavailable`.

`POST /messages/{id}/page-feedback` accepts:

```json
{"block_key":"A|prose|hash|0", "kind":"wrong", "note":"Optional reader comment"}
```

Kinds: `useful`, `wrong`, `followup`. Returns 201 `{id,block_key,kind}`. A key not
in the saved message returns 422 `page_block_unknown`. Feedback records actor and
UTC time in `page_feedback`, cascading with the message. Follow-up generation
is an ordinary message in the same thread; clicking follow-up prepares an editable
question and saves feedback, then the reader sends it.
