# Keep a notebook up to date

Open **Learning / 持續學習** in a notebook. The overview shows coverage, starter
questions, the latest run, budget use and storage headroom. Inbox, Gaps, Watches and
Quality are adjacent tabs. Source guides appear in the existing source viewer;
the overview is also available in the notebook's right panel.

In Settings, choose a daily time, IANA time zone, English or Traditional Chinese
(Taiwan), a model profile and hard daily limits. The default model is the `fast`
profile from your model configuration. Learning starts off; enable it and save Settings
to activate the notebook-local schedule. Adding a watch preserves that choice.
Both `glm serve` and `glm worker` must run for
scheduled work and ingestion to progress.

Add a page, feed, query, sitemap or existing-sources watch. New outside material
waits in the inbox unless that watch has automatic acceptance enabled and the
candidate meets its similarity threshold and daily cap. An empty notebook has no
similarity basis: review its first sources manually. Existing accepted URL sources
refresh in place, gaining a version only when extracted text changes. Cosmetic HTML
changes and HTTP 304 responses do not create versions.

An unnamed URL watch lets ingestion choose and update the document's title. An
explicit watch or feed title is producer-given and stays unchanged on refresh.
Old digest links retain their source, version and character range: they still open
the cited text after a refresh replaces old passages and retention releases the old
URL original. The old raw download may return “original no longer kept”; its stored
text remains available.

In the inbox, focus a row and use **J/K** to move, **A** to accept, **R** to reject.
Shortcuts do not run while editing a form or using a child control. Rejected URLs
remain remembered. Accept queues a fetch and ingestion; a failed acceptance displays
its error and can be retried. Gaps collect partial or unsupported answers, count
similar questions, search for outside sources and link candidates back to the question.
You can dismiss irrelevant gaps or reopen them. Adding a source says “ask again”;
only a later grounded answer to the same clustered question marks the gap answered.
Unanswered additions return to open after seven days. Questions are not automatically
re-asked. With `GLM_SEARXNG_URL` unset, gap search makes no model or search call.
With a provider, a gap gets at most three searches, spaced by one, two and four days.
**Search again** resets that limit.

Guides and overviews help navigation. Their writing never enters the learning
evidence pool. Digests contain a short model-written synthesis with a citation on
every statement, followed by an operational change report with source-version links
and exact original excerpts. They carry a Derived badge and are disabled for retrieval,
but remain readable in Learning and sync
to the Joplin gateway's derived folder when that gateway is enabled. Channel delivery
requires the channels feature; without its handler the notice is quietly skipped.
If the model or daily budget is unavailable, the operational report still arrives,
with the reason synthesis was skipped. Model-written implications still deserve the
reader's scrutiny.

```sh
glm watch add research feed --target https://example.org/feed.xml --title 'Research updates'
glm watch add research query --target '臺灣 行人 遮蔭研究'
glm watch add research sources
glm watch list research
glm watch run research                       # check due watches
glm watch run research --watch-id WATCH_ID   # explicitly check one now
glm watch rm research WATCH_ID
glm inbox list research
glm inbox accept research CANDIDATE_ID
glm inbox reject research CANDIDATE_ID
glm gaps list research
glm gaps dismiss research GAP_ID
glm gaps dismiss research GAP_ID --reopen
glm learn run research --dry-run
glm learn run research --force-digest
glm learn status research
glm quality research
glm learn run research --embedding-set SET_ID
glm learn configure research '{"daily_at":"07:00","timezone":"Asia/Taipei","language":"zh-Hant"}'
```

Commands enqueue work and print JSON. Run history and job status distinguish a
successful request from completed work. CLI `configure` merges the supplied fields
into the existing learning policy. See [API policy fields](api/learn.md) for limits.

## Deployment settings

| Variable | Meaning |
| --- | --- |
| `GLM_SEARXNG_URL` | SearXNG base URL; JSON search must be enabled |
| `GLM_LEARN_SEARCH_PROVIDER` | `searxng` (default) or deterministic `fake` |
| `GLM_LEARN_FAKE_RESULTS` | Test-only JSON array of `{url,title,snippet}` |
| `GLM_LEARN_FETCH_BYTES` | Per-response body bound; default 2097152, also bounded by ingestion settings |
| `GLM_PUBLIC_URL` | Public server origin for digest and notification links |

Learning inherits the ingestion SSRF guard and private-URL policy. Do not enable
private URLs for public, untrusted notebooks. The explicitly configured SearXNG
service can be private; that exception never extends to its redirects or results.
Only query text is sent to search. Robots disallow rules are honored. Hosts requesting
`crawl-delay` or `request-rate` are deferred because cross-worker host throttling is
not implemented. Failed watches back off exponentially, up to one week or the
configured cadence when that is longer.

Three consecutive terminal run failures pause scheduling. The reason appears in
Learning Settings; correct the cause, enable learning and save to resume. Retried
attempts of one run count once. Ordinary watch/source/model item failures are
reported separately, back off and allow the rest of the run and its digest to finish.

## Relevance threshold calibration (`multilingual-e5-small`)

With the in-database `multilingual-e5-small` ONNX model (`passage: ` vs `query: ` prefixes),
cosine similarity lives in a narrow cone where even unrelated texts score `0.73–0.81`.
Measured in `tests/learn/test_review1.py::test_item8_onnx_relevance_score_calibration`:

| Passage → Candidate query | Related | Loosely related | Unrelated |
| --- | ---: | ---: | ---: |
| Traditional Chinese (`zh-Hant` → `zh-Hant`) | 0.905 | 0.820 | 0.812 |
| English (`en` → `en`) | 0.911 | 0.812 | 0.777 |
| Cross-lingual (`zh-Hant` → `en`) | 0.816 | 0.758 | 0.728 |
| Cross-lingual (`en` → `zh-Hant`) | 0.837 | 0.796 | 0.775 |

The default automatic-acceptance `relevance_threshold` is **`0.84`** (above all loosely
related and unrelated pairs). Each candidate's score is shown in the inbox as both its
`0.00–1.00` value and percentage (for example `0.90 (90%)`) so you can calibrate a
watch's threshold for monolingual (`0.84–0.88`) or cross-lingual (`0.80–0.84`) feeds.

## Bounds and interpretation

Work is deliberately finite: a run processes at most `max_items` entries per step;
the overview covers at most 50 current sources. Large guides resume their saved parts
on subsequent days. Feeds currently inspect a bounded first page and sitemap indexes
are not recursively traversed. Tune watch targets to narrow feeds or sitemap URL sets.
Daily limits are shared by scheduled runs and manual acceptance, with UTC-day accounting.
Guide input defaults to 24,000 estimated tokens per call, including the complete
prompt and serialized references. Returned text is charged with `estimate_tokens`;
unused output allowance is released. Settings shows pending guides and an approximate
completion time; a zero budget is shown as blocked. Estimates are not provider bills.

The reproducible 16-document repository workload (2,076 passages, 391,797 passage
tokens) needed nine calls / 79,560 estimated tokens on day one, and 48 calls /
871,724 tokens over eleven simulated days for all guides and the overview. This uses
the deterministic model, 40 calls / 100,000 tokens daily and no quality checks or
digest generation. Run `GLM_LEARN_MEASURE=1 pytest-disktmp uv --directory server run
pytest -q -s tests/learn/test_measurements.py` to repeat it. Real outputs vary.

Storage reports schema segment allocation against 20 GiB, including indexes, not
just uploaded byte sizes. The forecast is a rough allocation-growth estimate and may
be absent when there is no growth. Intake reserves headroom; source deletion purges
old soft-deleted sources after `retention_days`. Discovery bodies are never persisted
as blobs. HTTP validators/robots working data expire after `inbox_days`; inbox previews
are cleared on expiration. Learning run/checkpoint history and derived digests remain
for audit. Source bytes belong to ingestion and its retention, outside the discovery
megabyte allowance. A source validator probe reads headers only; ingestion fetches
and extracts after any response other than 304.

The base retrieval API on this branch defaults `include_derived` to true. Learning
always supplies false for evidence queries and keeps its digest notes disabled; its
other generated material is outside source/chunk tables entirely. The separate
answers/retrieval review must address the global default. Enabling a derived source
through the general sources API can expose that source to the existing answer path;
learning does not modify those protected modules.

## Local verification

`pytest-disktmp uv --directory server run pytest -q tests/learn` uses disposable
Oracle schemas, deterministic models/search and ephemeral local HTTP servers.
`make check` runs the full gate; `make e2e` exercises the browser with feature-local
mocks. Set `GLM_SHOTS_DIR` to choose the browser screenshot destination.

`uv --directory server run python ../dev/learn-smoke.py` runs a bounded acceptance
demo against `$GLM_TEST_ADMIN_DSN`, creating and dropping its own random `GLMT_` schema.
It starts API/worker processes on `$GLM_PORT`, stops them afterward and writes redacted
results and logs to `--report-dir`, `GLM_LEARN_SMOKE_REPORT_DIR`, or
`~/.cache/google-lm/learn-smoke` when neither is set. It performs no cloud or real-model calls.
