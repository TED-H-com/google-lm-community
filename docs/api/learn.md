# Learning API

All paths below are relative to `/api/v1/notebooks/{nb}`. Reads require `read`;
mutations require `write`. Errors use the foundation's `application/problem+json`
format. List endpoints return `{items, next_cursor}` and accept `limit` (1–200,
default 50) and `cursor`. Network/model work runs in jobs, never in API transactions.

| Method | Path | Result |
| --- | --- | --- |
| GET / POST | `/watches` | List / create a watch (201) |
| PUT / DELETE | `/watches/{id}` | Replace configuration / remove (204); inbox history remains |
| POST | `/watches/{id}/run` | Queue a run that checks this watch regardless of its next-check time (202) |
| GET | `/inbox?state=new` | Candidates; states `new`, `accepted`, `rejected`, `expired` |
| POST | `/inbox/{id}/accept` | Candidate with acceptance job ID (202) |
| POST | `/inbox/{id}/reject` | Reject a new candidate; its URL remains remembered |
| GET | `/gaps?state=open` | Optional state filter; omitted returns all states |
| PATCH | `/gaps/{id}` | `{ "state": "open" }` or `{ "state": "dismissed" }` |
| GET | `/sources/{id}/guide?version=1` | `{guide: row-or-null, error: string-or-null}`; omitted version selects the current version |
| GET | `/learn/overview` | `{overview: row-or-null}` |
| GET | `/quality` | Metric series, newest first |
| GET / PUT | `/learn/settings` | Read / replace learning policy and reconcile its schedule |
| POST | `/learn/run` | Queue orchestrator job (202) |
| GET | `/learn/runs` | Durable run records, newest first |
| GET | `/learn/status` | `{settings, usage, runs, scheduled, schedule, search_configured, backlog}`; usage is the current UTC day's ledger |
| GET | `/learn/digests/{id}` | Derived digest `{id,title,provenance,status,text}` |
| GET | `/learn/evidence/{id}?version=1&start=0&end=20` | Exact original-source excerpt; end is exclusive |

Example watch:

```json
{
  "kind": "feed",
  "target": "https://example.org/feed.xml",
  "title": "Research updates",
  "enabled": true,
  "interval_hours": 24,
  "auto_accept": false,
  "relevance_threshold": 0.84,
  "daily_cap": 5,
  "url_prefix": null
}
```

Kinds: `url`, `feed`, `query`, `sitemap`, `sources`. `query` takes query text as its
target; `sources` needs no target. Sitemap prefix checks require the same origin
and a matching path prefix. RSS, Atom, JSON Feed and sitemap `urlset` are supported.
Sitemap index recursion is deliberately not followed. Sitemap entries are filtered by
prefix before newest-lastmod ordering and pagination; a persisted cursor continues
the next page. Feed GUID/ID takes precedence over its URL for entry identity.
`interval_hours` advances from the previous planned time with tolerance of interval/48,
capped at 30 minutes. Subdaily watches advance the shared schedule when necessary;
they do not install separate jobs. Removing a watch removes its cadence, leaving
other watches and inbox history intact. Deleted sources leave the refresh query.

When watch processing is enabled, a new enabled subdaily watch is due immediately.
Successful and failed checks both advance its next-check time. After any already-due
occurrence is dispatched, a budget stop that skips watch processing defers subdaily
checks until the UTC budget reset; the regular daily schedule may run sooner.

啟用追蹤處理時，新啟用且間隔短於一天的追蹤項目會立即到期。檢查成功或失敗後，
下一次檢查時間都會往後推。若預算上限使追蹤步驟遭略過，已到期的排程派送後，
短於一天的追蹤檢查會延至 UTC 預算重設；一般每日排程仍可能較早執行。

Candidate fields include URL, title, snippet, reason, origin (`watch` or `gap`), watch
and gap IDs, relevance (0–1), content hash, state, source ID, job ID and last error.
Relevance is the best cosine similarity to current enabled original passages using
the active embedding set. An empty notebook gives zero. Normalized URLs are deduplicated
before insertion; extracted-text hashes are reconciled after ingestion. Acceptance failures
return the candidate to `new` with `last_error`, allowing an explicit retry. Acceptance
is asynchronous: `accepted` does not itself mean the source is ready.

If the active embedding set changes and its previous vector table is removed during
candidate scoring, the scoring retries once with the new set.

候選項目計算相關性期間，若目前的嵌入集合已切換且舊向量表已移除，
系統會使用新集合重試計算一次。

When the embedding model is rebuilt or differs during restore, knowledge-gap vectors are
rebuilt for the active model so related questions continue to match existing gaps.

重建嵌入模型，或還原時嵌入模型不同，系統會依目前使用的模型重建知識缺口向量，
讓相關問題仍能比對到既有缺口。

Run request (all fields optional):

```json
{"dry_run":false,"force_digest":false,"watch_id":null,"embedding_set_id":null}
```

The returned job is the request receipt. Follow `/learn/runs` for `running`,
`completed`, `budget`, `failed`, or `dry_run`. A second request during an active run
does no work. A dry run records its plan without external calls or content writes.
`embedding_set_id` evaluates an existing embedding set without switching the active set.
Reports include checked watches, candidates, gaps collected/resolved, guides,
quality metrics, storage, skipped steps, errors and reserved usage. A budget stop
still completes ingestion settling, source-to-gap linking, housekeeping and an explanatory digest.
Terminal run failures count once; three consecutive failures disable `learn.daily`.
`schedule` reports `{failures, paused, last_error, failure_limit:3}`. Saving settings
resets the count and resumes scheduling if enabled. Item failures do not fail the run.
Errors appear on watches, sources, gaps or guide responses and in the run report.

Policy is stored in `notebook.settings.learn`. PUT replaces the learning policy
(omitted fields take the defaults below) and preserves unrelated notebook settings.

| Fields | Defaults |
| --- | --- |
| `enabled`, `watches`, `gaps`, `guides`, `overview`, `quality`, `digest`, `notifications` | `true` |
| `daily_at`, `timezone`, `language`, `model_profile` | `07:00`, `UTC`, `zh-Hant`, `null` (fast slot) |
| `model_calls`, `model_tokens`, `pages_fetched`, `new_sources`, `megabytes` | 40, 100000, 100, 20, 50 |
| `max_items`, `overview_changes`, `inbox_days`, `retention_days` | 50, 3, 30, 30 |
| `guide_tokens` (complete input prompt budget per guide call) | 24000 |
| `quality_k`, `quality_questions`, `quality_drop`, `gap_similarity` | 5, 30, 0.2, 0.88 |

Daily budgets reset at UTC midnight; the schedule and digest date use the configured
IANA time zone. New notebooks report `enabled=false` until explicitly configured;
the `true` policy default above applies to an explicit PUT. Calls reserve
`estimate_tokens(system + serialized payload)` plus the full output allowance, then
charge the estimated reply and release unused output. Failed/uncertain calls retain
their reservations. HTTP attempts,
redirects and robots checks count as pages. Download reservations are refunded down
to the received body size, including on failure. Validator probes read no body;
all source bytes are downloaded by ingestion, outside the discovery byte allowance.
Robots rules are fetched without validators because no response body is retained.
Feed/source validators are reused only after completed processing; an interrupted
download-to-processing handoff or failed ingestion requires a fresh check.

Learning fetches request an uncompressed response. A gzip or deflate response is
decoded incrementally and charged against the decoded byte allowance. Stacked
gzip/deflate encodings are supported, and other encodings are rejected.

學習擷取會要求未壓縮的回應。gzip 或 deflate 回應會逐步解壓縮，並以解壓縮後的
位元組計入額度；支援多層 gzip／deflate 編碼，其他編碼會遭拒絕。

Lowering a budget also
applies to running jobs; increasing it does not enlarge a saved run's allowance.
These figures are safety limits, not provider billing measurements. Derived digest
notes are exempt from the outside-source count so a budget stop can explain itself.
Backlog estimates include saved guide parts and return `estimated_days:null` when
the configured budget cannot advance them. Gap search is a zero-cost no-op without
`GLM_SEARXNG_URL`; otherwise it permits three attempts with day backoff, reset by
PATCH state `open`. A source addition is `source_added`, not answered. Only a later
grounded answer marks `answered`; after seven days without one it returns to open.

Guides, overviews, gap descriptions and generated questions have `provenance=derived`
in their own tables. Guides expose checked source/version/range references (chunk IDs are informational), exact
quotes and Python Unicode-code-point ranges. Invalid quote references are dropped.
The evidence endpoint rejects derived, deleted or disabled sources and invalid ranges
(maximum excerpt 8000 code points). Digest sources are managed derived notes with
`enabled=false`; their text is available through the digest endpoint and Joplin.

Quality rows contain `embedding_set_id`, ordered stable `question_ids`, `sample_size`,
`k`, `recall`, `mrr`, `alert`, and timestamp. A hit must retrieve the original sampled
source/version/range and contain its mechanically verified minimal answer. Deleted, disabled and
superseded passages retire from evaluation. An alert compares the same question set
and k; an absolute drop of at least `quality_drop` in recall or MRR triggers it.
A quality run that scored no query writes no measurement row and reports
`quality: {"measured": false, "reason": "..."}` in the run report.
This measures retrieval, not answer correctness or general model quality.

當檢索品質檢查未評分任何查詢時，不會寫入品質測量紀錄，且會在執行報告中回報 `quality: {"measured": false, "reason": "..."}`。

## Integration contracts

- Schedule name `learn.daily`, kind `learn.run`. Worker must be running.
- `learn.run`: RunInput payload, or `{scheduled:true}` from the scheduler.
- `learn.step`: `{run_id,stage,poll?}`. Internal stage indexes are persisted.
- `learn.accept`: `{candidate_id,run_id:null|string}`. Internal acceptance queue.
- `source.ingest`: unchanged ingestion contract for every original/digest source.
- `channel.notify`: `{target:"all",kind:"digest",title,body_markdown,link,source_id}`,
  dedupe key `channel.notify:digest:{local-date}`. Learning enqueues only when the auto-discovered handler exists; channels
  deliver. Otherwise the notice is skipped without leaving an unknown job. At most one notification is queued for each local date, even after completion.
- Digest metadata: `managed_by="learn"`, `learn={kind:"digest",run_id,date}`.
- Accepted-source metadata: `learn={candidate_id,watch_id,gap_id,origin}`, plus `final_url`.
- Migrations `050_learning.sql`, `051_learn_review1.sql`, `052_learn_takeover.sql`, `053_gap_reembedding.sql`; no cross-notebook references, state files or new scopes.

Stages are collect → watches → settle → resolve → guides → gaps → overview → quality
→ housekeeping → digest. Each stage advances transactionally with its next job;
effects and model/network responses have durable checkpoints. A job lease is checked
before writes. Model/network operations release Oracle connections. Settling uses
up to 60 delayed jobs, ten seconds apart; unfinished ingestion is reported and checked
by a future run. Long guides persist leaf summaries and hierarchical reductions across
daily runs. A later request closes a terminal stage's run once and starts a fresh run. Partial
guides survive across runs. Repeatable failures such as invalid model output or refused
input store a public error message without the model reply. Older cached errors are
checked again before reuse. A new run retries the item after the input changes or one
day passes. Rate limits, timeouts, connection failures and 5xx errors are not cached.
Verification failures retire only that quality-question text. Provider failures remain retryable.

模型輸出未通過驗證或輸入遭拒絕等可重現的錯誤，只會記錄可公開的錯誤訊息，不會保留模型回覆。沿用舊快取前會重新檢查錯誤訊息。輸入變更或經過一天後，新一輪執行才會重試該項目。速率限制、逾時、連線失敗與 5xx 錯誤不會被快取。
