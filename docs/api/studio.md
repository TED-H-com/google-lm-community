# Studio API

Studio stores every generated output in the notebook's Oracle database with
`provenance="derived"`. It only selects enabled, ready, original source passages.
All offsets are Unicode code points over a pinned source version. Citations use
`glm.answer.types.Citation`: marker, chunk/source IDs, source title/kind,
provenance, version, character range, page/heading, quote, and availability.

The prefix below is `/api/v1/notebooks/{nb}/artifacts`. Create and list are that path with no trailing slash; every other row is a suffix of it. Ordinary reads require
`read`; writes require `write`. Reading or rotating the private podcast feed URL
requires the `tokens` scope. Browser cookie writes use the existing
`X-GLM-Request: 1` protection.

| Method and path | Behavior |
| --- | --- |
| `GET /kinds` | Discovered kind IDs, labels, view hints and JSON Schema for parameters |
| `GET /sources` | Eligible source IDs/titles, cursor pagination |
| `POST /estimate` | Pre-run call, token, `source_basis`, and speech estimate from stored `chunks.token_estimate`, holding no DB connection across profile resolution |
| `POST /api/v1/notebooks/{nb}/artifacts` | Create artifact and enqueue `studio.generate`; 202 with artifact and `job_id` |
| `GET /api/v1/notebooks/{nb}/artifacts` | Summaries with stored state and `progress: null` when no job is linked, otherwise state and job progress. `{items,next_cursor}`, `limit=1..200`, ULID cursor. `source_basis` and `schedules` are on the artifact detail |
| `GET /{id}` | Content, citation snapshots, accounting, parameters, job error, binary parts, and template `schedules`. As in the list, an artifact without a job retains its stored state and returns `progress: null` |
| `GET /{id}/events` | SSE `artifact.progress` with state, progress and error. The stream closes after the snapshot for a terminal artifact or one without a job. |
| `POST /{id}/cancel` | Only `queued` and `running` artifacts move to `cancelled`, with or without a linked job. Cancellation revokes any active lease and keeps completed checkpoints. All other states are returned unchanged. |
| `POST /{id}/resume` | New job for failed/cancelled artifact; reuse its manifest and checkpoints whose `input_hash` matches |
| `POST /{id}/regenerate` | Optional partial `Regenerate` override body (`{kind?, title?, language?, parameters?}`); creates a new artifact reusing the source artifact's content parameters while clearing `notify`, `schedule_name`, and `changed_since` |
| `DELETE /{id}?delete_schedule=false` | Cancel and remove artifact/checkpoints and purge unreferenced blobs; `delete_schedule=true` (off by default) removes a schedule only when `{id}` is the template artifact that owns it, never when `{id}` is a scheduled output run |
| `GET /{id}/audio`, `HEAD /{id}/audio` | MP3 audio for `ready` artifacts; single byte and suffix ranges (`206`/`416`), falls back to `200 OK` with the full body on unsupported or inverted ranges (`bytes=0-99,200-299`, `bytes=5-2`), supports `HEAD`, and shields each 512 KiB slice read with `protected(...)` |
| `GET /{id}/export?format=markdown\|html\|csv\|json` | Markdown and HTML include passage links. CSV supports flashcards, quizzes and extraction. JSON is specific to extraction. HTML escapes model text. |
| `POST /{id}/note` | Idempotent derived note + `source.ingest` (recreates note if prior note source was soft-deleted); returns `source_id` and optional `job_id` |
| `POST /{id}/schedule` | Create/update a Studio recurring schedule owned by template artifact `{id}` |
| `GET /schedules` | List Studio schedules with `id`, `name`, `enabled`, `consecutive_failures` and `paused_reason`. `last_error` is under `last_artifact` |
| `PATCH /schedules/{schedule_id}` | Pause (`enabled=false`) or resume (`enabled=true`, resetting failure counters) a schedule addressed by `id` (or `name` fallback) |
| `DELETE /schedules/{schedule_id}` | Delete a Studio schedule addressed by `id` (or `name` fallback) |
| `GET /templates` | Notebook-local reusable custom instructions |
| `POST /templates` | `{title,instruction}`; creates reusable instruction |
| `DELETE /templates/{id}` | Remove reusable instruction; existing artifacts retain their resolved instruction |
| `GET /feed-token` | `tokens` scope: return the private RSS URL without rotating the secret (creating one if none exists yet) |
| `POST /feed-token` | `tokens` scope: rotate the private RSS secret and invalidate all previous subscriber URLs |
| `GET /feed.xml?token=…`, `HEAD /feed.xml?token=…` | Private RSS 2.0; an absent, malformed, or wrong token returns `404 not_found`, except that unavailable notebook credential configuration returns `503 notebook_configuration_unavailable`, and session exhaustion returns 503 with `Retry-After` |
| `GET /feed/{id}/audio?token=…`, `HEAD /feed/{id}/audio?token=…` | Token-authenticated enclosure for `ready` artifacts with the same uniform `404` check, range fallback, `HEAD` support, and `protected(...)` slice reads |

The feed and its audio return `503` with `Retry-After: 30` if Oracle refuses a session for
lack of capacity, including when the presented feed token has not yet been verified.

若 Oracle 因容量不足拒絕連線，訂閱資訊與音訊會回傳 `503` 和 `Retry-After: 30`；
即使提供的訂閱權杖尚未完成驗證，仍可能收到此回應。

SSE events are **current snapshots**, not an event history. `Last-Event-ID`
suppresses an identical initial snapshot; clients can always reconnect or GET the
artifact. The stream releases its database connection between polls. Polling
`GET /api/v1/notebooks/{nb}/artifacts` is an alternative to holding an SSE connection.

## Create

```json
{
  "kind": "audio_overview",
  "title": "本週研究重點",
  "language": "zh-Hant",
  "parameters": {
    "source_ids": null,
    "length": "short",
    "focus": "步行路線與大眾運輸",
    "audience": "研究團隊",
    "model": "claude",
    "speech_profile": "taiwan",
    "hosts": [{"name": "小林"}, {"name": "小陳"}],
    "tone": "自然、清楚、好奇",
    "pronunciation": {"SQL": "S Q L"}
  }
}
```

Kinds: `briefing`, `study_guide`, `faq`, `timeline`, `mind_map`, `flashcards`,
`quiz`, `comparison`, `custom`, `audio_overview`, `extraction`.

For `extraction`, supply `parameters.fields` with 1–12 distinct, trimmed
column names of 1–80 Unicode code points each. Regeneration merges supplied
parameters with the stored content parameters and validates the resulting
`Create`. Omitting `fields` reuses prior names. An effective extraction request
with no columns returns HTTP 422 before enqueueing a job.

Each selected, enabled, ready original in the time window appears once in
`content.table`, with `source_id`, `source_title`, `cells` and `incomplete_fields`.
If no eligible originals match, generation fails before any model call.
For example, a successful price lookup and a missing date can produce this row.

```json
{
  "source_id": "01J00000000000000000000000",
  "source_title": "Price list",
  "cells": [
    {"field": "Price", "value": "$49/mo", "refs": [3]},
    {"field": "Date", "value": null, "refs": []}
  ],
  "incomplete_fields": []
}
```

Studio verifies each proposed value separately against each referenced original
and its explicit quote. Multiple sources can share a value only when each
supports it. The first verified candidate in passage order wins, with response
order breaking ties. Only the chosen units and their narrowed citation ranges
appear in sections, results and exports. Check semantic relevance manually.
The model can overlook a value, especially if it spans two passages.

An explicit `{"units":[]}` completes a batch with no values. A null cell has
empty `refs`. A source with no usable passages gets all fields marked incomplete.
Rejected output marks the column in `incomplete_fields` for every source in
that batch, including any with a verified value. A continuation after a token
cut only requests the remaining units, so it cannot clear earlier rejections.
A clean, complete retry of the whole batch for that column can clear the flag.
A ready artifact can therefore carry incomplete results. The
`accounting.dropped_units` count includes rejected proposals across attempts.
A proposal with one or more invalid references counts once, even if another
reference supports a value. An unreadable response also counts once. The
verified reference counters count successful checks across attempts. Use the
table's `refs` and the artifact's `citations` for the final evidence.
An unfinished continuation or exhausted budget fails visibly.

Extraction JSON preserves `provenance`, `fields`, `rows` and full `citations`.
CSV quotes every field, replaces control and formatting characters (including
tabs and line breaks) with spaces, and adds a leading apostrophe for potentially
active spreadsheet prefixes. Its last column lists incomplete fields. Markdown,
HTML and derived notes mark incomplete cells inline.

Omitted language uses notebook `settings.language`, falling back to English;
Chinese notebook language tags normalize to `zh-Hant`. No Simplified conversion
is performed. `source_ids=null` selects all eligible sources; an explicit list
restricts them. `changed_since` is an optional UTC timestamp. `things` and
`dimensions` parameterize comparison cells. Cells with the same text keep
separate citations by subject and dimension. Timeline events with the same
text on different dates also remain distinct.

Custom artifacts require an `instruction` or `template_id`. Creation copies
the template instruction into the artifact. Regeneration uses this saved text
or an explicit instruction edit, even after template deletion. Omitting,
clearing or echoing the original template ID leaves the new artifact detached
(`template_id: null`). A different template ID selects a new template whose
instruction takes precedence over any supplied text. A missing replacement
returns HTTP 404. A blank custom instruction without a replacement returns 422.

`model` resolves through the model profiles using the **`chat`** slot for the
section/artifact writer; when a large notebook uses the map/reduce path and
`model` is omitted, the map reducer resolves through the **`fast`** slot, sizing
map batches by the reducer profile's own `max_input_tokens` and
`max_output_tokens`. Notebook `settings.studio` (`context_tokens`/`max_input_tokens`,
`output_tokens`/`max_output_tokens`, `total_tokens`) can lower these caps for a
notebook, but can never raise the operator's or profile's ceiling.

Text length is a generation instruction and scales section output budgets. Audio
requests target about 5, 12, or 20 minutes for short/standard/long.
`duration_minutes=1..30` overrides that target; actual recorded duration is
authoritative, and short evidence can yield a shorter script (up to 5 chapters).
Hosts are exactly two, with optional voice overrides. Voices otherwise come from
the speech profile's language-specific pair.

## Content, grounding, and durability

`content.sections` contains `{id,title?,source_basis,original_passages,guide_units,units}`.
Each unit has `text`, `refs` (integer citation markers), and `quotes`
(`[{marker, quote}]`). Additional fields are `question`, `choices`, zero-based
`correct`, `date`, `subject`, `dimension`, integer `speaker` (1 or 2), recursive
`children`, and optional `unverified: true` with `unverified_reason`.

Every node requires references and verbatim quotes:
1. **Quote verification (`glm.answer.quotes`)**: Each reference's `quote` is
   verified against its cited passage via `glm.answer.quotes.verified_ranges` /
   `locate`, narrowing `artifact.citations` to the verified quote span
   (`char_start`, `char_end`, `quote`) when it contains the verified figures and
   dates. Otherwise, a cited passage is widened to its full text only when its own
   full text contains an accepted figure or date that its own quote does not contain,
   while every other citation stays on its quote. References whose quotes do not match are
   repaired once with the failure reason and dropped if they still fail; a unit
   with no remaining verified reference is marked `unverified: true`.
   Missing original text or a missing explicit quote never verifies. Several quotes
   from one passage receive separate markers/ranges when their quotes already contain
   the support; intervening text is not included in that case.
2. **Normalized figure and date check**: Every model-written field (`text`, `date`,
   `question`, `choices`, `subject`, `dimension`) is normalized with
   `unicodedata.normalize("NFKC", ...)` and character-scanned (never using regex
   `\b`, so digits adjacent to Han characters or units such as `成長12%`, `2026年`,
   `64GB`, `1990s`, and `1.2k`/`1,200` are handled) to verify that every number
   (`Decimal`) and structured date (`YYYY-MM-DD`, `YYYY年M月D日`, `5 March 2026`,
   `March 5, 2026`, `March 2026`) appears in the cited passages.
3. **Explicit non-goals of mechanical verification**: This check verifies quote
   location, numbers, and structured dates. It does **not** verify unquoted proper
   names, transliterations (`蔡英文` / `Tsai Ing-wen`), acronyms (`GDP` / `gross
   domestic product`), morphological variants (`Japan` / `Japanese`), or semantic
   entailment; users must inspect the cited passages.
4. **Propagation of `unverified`**: Extraction drops unverifiable candidates as
   described above. Other formats preserve units still unverified after repair with `unverified: true` and `unverified_reason`,
   displayed with an `Unverified` / `未驗證` badge across the UI (`Claim`, `Tree`,
   `StudyPlayer` before and after reveal, `AudioViewer`), Markdown, HTML, CSV,
   saved notes, and notifications, counted in `accounting.unverified_units`, and
   omitted from spoken `audio_overview` synthesis.
   Units and transcript entries explicitly carry `provenance="derived"`. An unverified
   audio turn remains readable with its reason and equal start/end timestamps, labelled
   Not spoken / 未朗讀 in the player.

若已驗證的引文包含檢查通過的所有數字與日期，引用範圍即為引文；否則僅當某段原始段落
全文含有其引文未包含但檢查接受的數字或日期時，才將該引用擴展為完整原始段落，其餘引用
仍維持在引文範圍。多個引文合計包含所需佐證時，分別引用，不包含其間文字。

The manifest pins original passages and ranges before calling a model:
- **Extraction (`source_basis="originals"`)** uses only the writer. Each column
  processes all original passages in source-aware batches with a local marker
  map. Large sources split across batches. The worker checkpoints each
  `section:{column_index}:{batch_index}` and retains the full source manifest.
  Preview estimates batch counts from stored statistics. Passage boundaries
  and escaped characters can change the actual count. The worker packs the
  actual passages, counts source mappings, and enforces the per-call and total
  reservations before calling the model. It never trims a batch to fit.
- **Fits-in-context path (`source_basis="originals"`)** for other kinds sends the
  original passages directly to every section when they fit the writer's context
  window and per-section share of `total_tokens` (`0` map calls).
- **Map/reduce path (`source_basis="guides"`)**: For other kinds, when the notebook exceeds the
  writer's context window, Studio maps passage batches with the reducer profile
  (`fast` slot by default) into proportional source guides occupying ~65% of the
  writer's evidence budget, and fills the remaining ~35% on each section call with
  original passages retrieved (`glm.retrieve.search`) and term-matched for that
  section so every section still sees verbatim original passages.
- **Cut-output continuation**: When a model call stops with `max_tokens`, `length`,
  or `model_context_window_exceeded` (or truncated JSON), Studio preserves all
  completed verified units (including completed branches of a `mind_map`), passes
  them in `context_data.accepted_units` with `continuation=true`, and requests the
  remaining units for the section from the same evidence (bounded to at most 4
  calls per step across job retries).
  A growing continuation that cannot fit its reserved context fails visibly rather
  than discarding accepted text or publishing an incomplete section.

Admission reserves four attempts for every map, optional per-map compression, and
writing step (one outline plus up to five audio chapters). Generation uses one map
level with bounded compression, and fails if those guides still cannot fit. Each call
must fit its assigned context and the remaining artifact reservation before invocation.
Each generation call has its own total deadline, configured by
`GLM_STUDIO_GENERATION_TIMEOUT` in seconds (default 600). A deadline failure closes
the model stream and records a `model_timeout:` code in the job's `last_error`.
每次生成呼叫皆有獨立的總時限，以 `GLM_STUDIO_GENERATION_TIMEOUT` 設定秒數
（預設 600 秒）；逾時會關閉模型串流，並在工作的 `last_error` 記錄 `model_timeout:` 代碼。
Each speech operation has one `GLM_STUDIO_SPEECH_TIMEOUT` deadline (default 120
seconds), including retries. A provider-requested delay over 30 seconds or beyond
the remaining deadline fails the attempt for the job queue to retry.
每次語音操作（包含重試）共用 `GLM_STUDIO_SPEECH_TIMEOUT` 時限（預設 120 秒）。
若供應商要求等待超過 30 秒或超過剩餘時限，該次嘗試會失敗並由工作佇列重試。
The estimate conservatively reserves cached steps too: only generation can compute their
complete input hashes. Small operator budgets can therefore reject a run that might have
succeeded without retries; the 400k-source/600k-total example is not an admitted worst case.

`studio_steps` checkpoints include manifest, map levels, outline, sections,
normalized WAV speech segments and final audio. Writes lock and verify the exact
unexpired queue attempt before publishing. Cancellation interrupts in-flight
provider operations; workers that lose a lease cannot publish. A durable per-call
budget reservation also counts interrupted/failed model calls. `accounting`
reports reserved budget tokens, `source_basis`, `unverified_units`,
`verified_refs_first_attempt`, and `verified_refs_after_repair` separately from
provider-reported token usage.
These are token estimates, not a billing guarantee: tokenizer estimates and provider
behavior can differ, and CLI providers do not enforce `Options.max_output_tokens` as
a remote hard limit. The saved round-2 CLI runs exceeded their old estimates; do not
interpret the reservation as an external-service quota.

Cancel and resume requests for the same notebook run one at a time. After a cancellation,
only an explicit resume can queue the artifact again.

同一本筆記本的取消與繼續請求會依序執行。取消後，必須明確要求繼續，才會重新排入產生工作。

A committed step or segment is reused on resume only when its `input_hash` matches
the current inputs. No Oracle transaction or connection spans a model or speech
call. Final audio assembly selects only the current script's expected segment keys
(`speech:000000`..`speech:{N-1:06}`) keyed by `audio_input_hash`. `ffmpeg` is
required at preflight and assembly for every speech provider so stored audio is
always `32 kbps` mono 24 kHz MP3 with ID3v2.3 chapter metadata and 180 ms turn
gaps. Intermediate `speech:%` step deletion, scheduled retention (bounding both
`ready` and `failed`/`cancelled` runs to `GLM_STUDIO_SCHEDULED_KEEP`), and
unreferenced blob purging run **after** the `publish` transaction commits in short
lock-free transactions without holding the `jobs` row lock, backed by indexes on
`studio_steps(blob_sha256)` and `artifacts(job_id)` (`066_studio_indexes.sql`).

## Scheduling and notification contract

```json
{
  "name": "monday-briefing",
  "spec": {"daily_at": "09:00", "timezone": "Asia/Taipei"},
  "weekday": 0,
  "changed_only": true,
  "enabled": true
}
```

Foundation schedules support intervals and daily time. Weekly Studio schedules
use daily dispatch plus a weekday guard (Monday=0). The job kind is
`studio.scheduled`; its payload is
`{name,artifact_id,request,weekday,timezone,changed_only,scheduled_for}`.
`scheduled_for` is the due occurrence as an ISO 8601 timestamp with an offset;
the weekday guard uses that occurrence in the schedule's time zone, even when the
job starts later. Jobs queued before this field existed use their creation time as
the best available approximation; it can differ from an overdue occurrence.
`scheduled_for` 為含時區偏移的 ISO 8601 預定時間；即使工作延後執行，也依排程時區中
該時間的星期判斷。舊版已排入佇列的工作沒有此欄位時，使用建立時間作為近似值；若排程
本已逾期，兩者可能不同。

Schedule names are
normalized with a single `studio:` prefix in the `schedules` table and exposed
without the prefix in Studio responses; schedules are addressed by `id` on
`PATCH /schedules/{schedule_id}` and `DELETE /schedules/{schedule_id}`. Only the
template artifact (`artifact_id`) owns the schedule; scheduled output runs have
`schedules=[]`, and deleting an output run never deletes the schedule.

Every terminal outcome of a scheduled dispatch or run that does not publish a
`ready` artifact (including `studio.scheduled` dispatch errors, final job failures,
worker lease expirations, and cancellations, deduplicated once per dispatch or
artifact in `recorded_outcomes`) increments `consecutive_failures`; after 3
consecutive failures, the schedule automatically pauses (`enabled=false`) and
records `paused_reason`. `last_error` is under `last_artifact`, not on the schedule.

Completion enqueues `channel.notify` with `kind: "job"` and dedupe key
`channel.notify:job:{artifact_id}` (so Studio notices never overwrite the learning
digest on `/digest`):

```json
{
  "target": "all",
  "kind": "job",
  "title": "…",
  "body_markdown": "**Briefing** · From 2 sources\n\n- First summary point [1]\n- Second summary point [2]",
  "link": "https://your-server/n/notebook/studio?artifact=…",
  "source_id": null
}
```

Each of the two summary lines in `body_markdown` is truncated at a word or
character boundary to at most 200 characters (`…`) while preserving citation
markers and `[Unverified]` tags. When `GLM_PUBLIC_URL` is unset (`None`), `link` is
`null` and podcast feed URLs are omitted from `body_markdown`. For `audio_overview`
with `GLM_PUBLIC_URL` configured and an enabled private feed, `body_markdown`
includes `Podcast feed: …`.

The private feed secret is a random 256-bit capability token stored in that
notebook's `studio_feed` table so the server can construct authenticated RSS and
enclosure URLs for podcast clients (which cannot send custom auth headers) and
notification bodies. It is never included in artifact or list responses; reading it
via `GET /feed-token` or rotating it via `POST /feed-token` requires the `tokens`
scope. Any absent, malformed, or wrong token on `/feed.xml` or `/feed/{id}/audio`
returns one identical `404 not_found` response before opening a database session.
If the notebook's own credential configuration cannot be read, the server instead returns
`503 notebook_configuration_unavailable`; no variable name or file path is returned.

若筆記本本身的憑證設定無法讀取，伺服器會回傳 `503 notebook_configuration_unavailable`；
回應不包含變數名稱或檔案路徑。
Treat URLs containing the token as credentials; use HTTPS and avoid logging feed
query strings at your reverse proxy. Rotation revokes the old link for all
existing subscribers.
