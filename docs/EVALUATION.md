# Evaluation Guide (`glm eval`)

This document describes the retrieval and answer quality evaluation suite in `eval/` and `glm/evaluate`: what it measures, how to interpret the metrics, how to add documents or questions, how to run against a notebook or model, and what the numbers do not tell you.

## 1. Layout and Components

```
eval/
  build/
    generate.py            Deterministic corpus and question generator (CC0-1.0)
  corpus/
    SOURCES.md             Provenance, authorship, and license declaration
    manifest.json          48 document records (id, path, title, language, provenance, kind)
    en-01.pdf .. en-16.md  16 English documents (.md, .pdf, .html, .docx)
    zh-01.md  .. zh-16.md  16 Traditional Chinese (Taiwan) documents (.md, .pdf, .html)
    mix-01.md .. mix-16.md 16 Mixed zh-Hant/en documents (.md, .pdf, .html, .csv, derived summary)
  questions/
    *.json                 240 question records across 15 categories (16 per category)
  baselines/
    retrieval.json         Committed local Oracle 26ai + multilingual_e5_small baseline
    thresholds.json        Per-variant regression tolerances for `glm eval compare`
  run.sh                   Disposable end-to-end retrieval gate script
server/src/glm/evaluate/
  dataset.py               Pydantic models, manifest/question loader, and `Dataset.check()`
  scoring.py               Gold-quote locator, retrieval/answer/language metrics
  build.py                 Queue-and-worker ingestion and notebook inventory verification
  runners.py               `run_retrieval` and restartable `run_answers`
  results.py               Append-only `.jsonl` journal, aggregation, `compare`, and `report`
```

## 2. What Is Measured and How to Read It

### 2.1 Gold Evidence by Quote, Never by Chunk ID or Offset

Every answerable question specifies `evidence` as a list of `{document, quote}` pairs where `quote` is an exact substring of the extracted text of `document`. At evaluation time:

1. `Dataset.check()` verifies that every `quote` appears **exactly once** in its target document, that every target document has `provenance == "original"`, that every required `fact` has at least one accepted spelling in the gold quotes, that `unanswerable` `absence_probes` never occur anywhere in the corpus, and that `derived-only` `derived_claims` occur only in `provenance == "derived"` documents.
2. `locate()` resolves each `quote` against the stored `source_versions.text_content` in the notebook database to obtain `(source_id, version, start, end)` in Unicode code points. If a quote is missing or ambiguous in the stored text, evaluation raises `CorpusError` rather than counting it as a retrieval miss.

### 2.2 Retrieval Metrics (`glm eval retrieval`)

For each question and each search variant (`text`, `vector`, `hybrid`, `gold`, and optionally `planned`):

- **`recall@5`, `recall@10`, `recall@20`**: Share of gold evidence quotes for the question that are **completely contained** within a single returned passage at rank $\le k$ (`hit.chunk.char_start <= start` and `hit.chunk.char_end >= end` and `quote in hit.chunk.text`).
- **`coverage@5`, `coverage@10`, `coverage@20` (partial coverage)**: Fraction of the gold quote's character span `[start, end)` covered by the union of returned passages from that source version in the top $k$. When a re-chunker splits a gold quote across two adjacent chunks, `recall@k` is `0.0` (strict miss) while `coverage@k` measures whether half (`0.5`) or both halves (`1.0`) were retrieved.
- **`mrr@20`**: Reciprocal rank ($1 / r$) of the highest-ranked passage at $r \le 20$ that strictly contains a gold quote (`0.0` if none in top 20; `None` for unanswerable and derived-only questions).
- **`derived_hits`**: Number of passages with `provenance == "derived"` returned when `include_derived=False` (must be `0`).
- **`no_answer_top_scores` / `answerable_top_scores`**: Distribution (`min`, `p50`, `mean`, `p95`, `max`) of top-1 passage scores for unanswerable vs. answerable questions. Note that in `glm.retrieve`, scores are Reciprocal Rank Fusion (RRF) values ($\frac{1}{60 + r_v} + \frac{1}{60 + r_t}$, max $\frac{2}{61} \approx 0.0328$), **not** calibrated cosine similarity probabilities.
- **`timing_ms`**: Per-search latency broken down into `embedding_ms`, `search_ms`, `planning_ms`, steady-state `total_ms` (which subtracts `session_warmup_ms`), and `session_warmup_ms` (reported separately only for calls that triggered Oracle's first-call in-session ONNX model load).

### 2.3 Search Variants

| Variant | Mode | Queries | Model Account Needed? |
|---|---|---|---|
| `text` | `text` (`CONTAINS` with `WORLD_LEXER`) | `[question]` | No |
| `vector` | `vector` (`VECTOR_DISTANCE` cosine) | `[question]` | No (in-DB ONNX) |
| `hybrid` | `hybrid` (in-SQL RRF of vector + text) | `[question]` | No |
| `gold` | `hybrid` + multi-query RRF | `[question, gold_translation]` | No (upper bound of translation) |
| `planned` | `hybrid` with `expand=True` | `SearchPlanner` (`fast` slot) | Yes (`--live-plan`) |

Planned retrieval checks the notebook's effective Fast profile (including any notebook
override) before writing results. A missing, unavailable, or fake profile cannot
start a live-planning run. To measure without a model, run a separate
`--variant hybrid` evaluation. Planned journals record the selected profile,
provider, and model at startup; use a fresh output path when changing the Fast
configuration. Readiness does not guarantee that individual model calls succeed:
inspect each row's planning status for fallbacks.

Planned retrieval and answer journals record the active planner prompt's
SHA-256. If you enable the Preview's first-turn translation option, they also
record its prompt's SHA-256. Both [Preview settings](#preview-bilingual-retrieval-planning)
are off by default. Start a fresh output when changing either.

### 2.4 Answer Metrics (`glm eval answers`)

Use `--context-mode retrieval` to test answers from ranked retrieval instead
of letting `auto` provide a small notebook in full. Start a fresh answer output
when changing context mode or the configured Fast profile. Each row records the
effective mode and writer passage IDs when the trace is available. The report
also groups by effective mode and language direction.

- `ranked_gold_passage_recall` checks whether raw ranked chunks contain each
  full gold range on the correct source version.
- `writer_gold_passage_recall` checks the primary passages selected for
  the writer, after selection and budgeting. It does not score any ancillary
  neighboring text or table headers; unresolved trace IDs remain unscored.
- `ranked_gold_range_coverage` and `writer_gold_range_coverage` measure the
  fraction of each gold range found across the union of matching primary chunks.
  Their per-item arrays follow the gold evidence order; null means unscored.
- A verified citation can overlap only part of a gold range. Do not interpret
  the three scores as a funnel. Rows with no observed context mode appear in
  an explicit unknown cohort, and reports show both row and scored-row counts.
  An error before context selection is unscored; a completed empty search scores
  zero. Selection is scored if it completed before a later writer failure, but
  selection does not prove the provider received the payload.

`glm eval answers` runs questions through `glm.answer.service.Answers` (creating a conversation thread, seeding `previous_turn` when present, running `plan` + `context` + `stream` + citation validation, and reading `retrieval_traces`):

- **`fact_coverage`**: Share of required `facts` present in `message.content`, matched deterministically via case-folded string search (`contains_fact`) with ASCII word-boundary guards so `9` does not match `95` and `SIG-9` does not match `SIG-91`. No LLM-as-a-judge is used.
- **`citation_precision`**: Share of `message.citations` that point to an `original` source version and overlap a gold evidence character range.
- **`verified_citation_precision`**: Share of `message.citations` whose quotation was verified in the cited passage (matching `source_versions.text_content[char_start:char_end]` with no unverified-quote warning), reported beside `citation_precision` so that verified quotations of non-gold passages (for example when explaining what original sources do cover on an unanswerable or derived-only question) are not confused with fabricated quotes.
- **`gold_citation_recall`**: Share of gold evidence quotes overlapped by at least one `original` citation in `message.citations` (plus `gold_citation_coverage` for exact character-span coverage).
- **`verified_gold_citation_recall`**: Share of gold items overlapped by an original citation that also matches the exact stored text and version, with no warning for its marker. Both checks must pass on the same citation. This is range-and-quote evidence, not semantic entailment or proof that the writer received the passage from retrieval. Overall reports include the total gold-item denominator and count of scored answers without citations. Start a new output path when rerunning an older answer journal so older rows cannot be mixed with the new metric.
- **`quote_range_mismatches` and `unverified_quotes`**: Count of citations whose stored `[char_start:char_end]` slice does not equal `citation.quote`, plus quote-verification warnings recorded by `glm.answer.citations.validate` in `trace["warnings"]`.
- **`no_citations`**: Boolean (`1.0` / `0.0`) indicating whether `message.citations` is empty.
- **`abstained`** requires an unanswerable response to report `evidence == "none"`, explain the gap and avoid the absent facts. Ordinary unanswerable cases also require zero derived citations. For derived-only traps, a response can mention the claim if the answer explicitly labels its limited support and every derived citation retains that provenance.
- **`derived_as_evidence`** flags any claimed independent evidence, any derived citation mislabeled as original, or any derived citation or trap value without a recognized disclaimer on derived-only questions. Inspect the actual wording as well. The label check uses a regular expression.
- **`language_match` and `traditional_clean`**: Prose language check (after stripping fenced code blocks, inline code, and URLs). Chinese questions require Han character ratio $\ge 0.15$; English questions require $< 0.15$. For `zh-Hant` and `mixed` questions, `traditional_clean` checks that no character in `prose` belongs to `SIMPLIFIED_ONLY` (a curated set of unambiguous Simplified-only code points excluding shared characters like `干`/`后`/`面`, while properly handling non-BMP CJK characters like `𠮷` and emoji).
- **Stage timings and tokens** include `planning_ms`, `search_ms`, `first_text_ms`, and `total_ms` from `retrieval_traces`, plus `input_tokens` and `output_tokens` from the writer. Fast usage requires a separate call log.

## 3. Running the Evaluation

### 3.1 Disposable End-to-End Gate (`eval/run.sh`)

```bash
./eval/run.sh
```

`eval/run.sh` verifies the corpus, creates a random `GLMT_<24-hex>` schema on `$GLM_TEST_ADMIN_DSN`, initializes it with `oracle_onnx`, ingests all 48 documents via `glm eval build`, runs `glm eval retrieval`, compares against `eval/baselines/retrieval.json` and `eval/baselines/thresholds.json`, and drops the disposable schema on exit. Locally it completes in **under 60 seconds** (~55s total).

### 3.2 Step-by-Step CLI Commands Against Any Notebook or Model

```bash
# 1. Verify corpus and question integrity (no DB needed)
uv --directory server run glm eval check

# 2. Ingest the evaluation corpus into an empty notebook
uv --directory server run glm eval build NOTEBOOK

# 3. Measure deterministic retrieval (text, vector, hybrid, gold)
uv --directory server run glm eval retrieval NOTEBOOK --output /tmp/retrieval.json

# 4. Measure live query-planning retrieval on cross-language categories
GLM_MODELS_FILE=/path/to/models.toml \
  uv --directory server run glm eval retrieval NOTEBOOK \
  --variant planned --live-plan --category cross-zh-en --output /tmp/planned-zh-en.json

# 5. Measure answers (restartable; skips completed questions in the .jsonl journal)
GLM_MODELS_FILE=/path/to/models.toml \
  uv --directory server run glm eval answers NOTEBOOK \
  --model claude --sample 40 --output /tmp/answers-sample40.json

# 6. Render a readable Markdown report or compare two runs
uv --directory server run glm eval report /tmp/retrieval.json
uv --directory server run glm eval compare ../eval/baselines/retrieval.json /tmp/retrieval.json
```

## 4. Adding a Document or a Question

1. **Adding a document**:
   - Place the file in `eval/corpus/` (or add its generator entry to `eval/build/generate.py` and re-run `uv --directory server run python ../eval/build/generate.py`).
   - Add its metadata (`id`, `path`, `title`, `language`, `provenance`, `kind`) to `eval/corpus/manifest.json` and document its authorship and license in `eval/corpus/SOURCES.md`.
2. **Adding a question**:
   - Create `eval/questions/<category>-<NN>.json` with fields `id`, `question`, `language` (`en`, `zh-Hant`, `zh-Hans`, `mixed`), `category`, `answerable`, `evidence` (`[{"document": "...", "quote": "..."}]`), `facts` (`[{"accept": ["..."]}]`), and optional `translation` (required for `cross-*`), `previous_turn`, `absence_probes`, or `derived_claims`.
3. **Verify**:
   - Run `uv --directory server run glm eval check`. Every gold quote must occur exactly once in its extracted document, every fact must appear in the gold quotes, and negative probes must not appear in original sources.

## 5. What the Numbers Do Not Tell You

- **Environment.** The ONNX retrieval benchmark missed its recall thresholds in a hosted CI run and met them on the reference machine.
- **Small per-category sample sizes ($n = 16$)**: Each individual category has 16 questions ($0.0625$ per question), and questions across categories reuse the same 48 underlying documents. Category-level numbers below 30 observations are exploratory and correlated; rely on `overall` ($n = 240$) and language-pair aggregates for regression gating.
- **String-matched facts vs. prose quality**: `fact_coverage` checks whether the required numbers, names, dates, or identifiers appear in the answer and does not judge tone, structure, or whether surrounding prose states the relationship backwards (e.g., swapping `v1.4` and `v2.0` values while naming both).
- **RRF score scale**: `top_score` in retrieval is a rank-reciprocal sum ($\le 0.0328$), not a semantic similarity score; high `no_answer_top_scores` reflect the absence of a distance threshold in `glm.store.retrieval`, not high cosine similarity.
- **Simplified Chinese lexical gap (`simplified-input`)**: Simplified Chinese questions against Traditional Chinese source text lose in the lexical `text` ranking (`recall@5 = 0.688` because `WORLD_LEXER` does not fold Simplified to Traditional code points) and are rescued by the multilingual `vector` ranking so `hybrid` reaches `recall@5 = 1.000`.
- **Deterministic tie-breaking across builds**: `glm/store/retrieval.py` and `glm/retrieve/__init__.py` weight multi-query RRF by within-query score (`w = hit.score / (60 + rank)`; final score `max(w) + 0.01 * (sum(w) - max(w))`) and break ties by `(source.title, source.origin_uri, chunk.ordinal, chunk.char_start, source-version content hash, chunk.id)` so distinct content has stable ordering across separately ingested notebook builds, including duplicate or missing titles. Identical documents remain evidence-equivalent.


Derived-only traps must name a topic whose words do not occur together in any
original document. The corpus regression checks every generated trap. Harbor's
trap is **certification**: the original Harbor policy discusses compliance, so a
question about compliance is partly answerable and cannot be a derived-only trap.

After an intentional corpus change, regenerate it with the command above, run
`GLM_EVAL_OUTPUT=/path/to/retrieval.json ./eval/run.sh`, and inspect the full result.
The disposable wrapper requires a new output path and JSONL sidecar for each run.
To resume the same benchmark against an existing notebook, use `glm eval retrieval`
with its original output path instead.
Comparison rejects a changed dataset fingerprint until the baseline is explicitly
updated. Use `glm.evaluate.results.write_compact_baseline` to write the reviewed
result to `eval/baselines/retrieval.json`, update the dataset fingerprint in
`thresholds.json` without relaxing tolerances, and run the gate again. Commit the
baseline separately; keep it below 200 KB and retain full details outside git.

## Preview: bilingual retrieval planning

Both Preview settings are **off by default**. With them off, ingestion and
retrieval keep the existing behavior, including the Fast prompt, language
checks and 30-second cache for source selections. The committed retrieval
baseline and thresholds are unchanged.

1. Set `GLM_ANSWER_BILINGUAL_PREVIEW=true` for the API, worker and any CLI
   processes you use. Restart running services with that environment. Configure
   the notebook's `fast` profile for planning.
2. For each source ingested before enabling the Preview, run
   `glm source refresh-language NOTEBOOK SOURCE_ID` to populate its mixed-prose
   signal. The [command](api/ingestion.md#preview-refresh-language-metadata-without-reprocessing)
   uses retained text, preserves versions and embeddings, and skips disabled
   sources and texts over 1,000,000 characters. An older source without a marker
   still uses its whole-document Han ratio. If you turn the Preview back on,
   refresh sources edited while it was off. The default worker ignores and
   preserves any existing marker, so it may describe an earlier version.
3. The Preview's first-turn translation-only option is also off by default.
   Set `GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY=true` alongside the main Preview
   setting to enable it. When translation is needed, Fast returns one translated
   line and the original question remains the first query. Follow-ups use the
   two-field JSON planner. An incomplete or rejected translation falls back
   to the original question. To return to the defaults, unset both variables
   and restart the affected processes.

The Preview chooses the translation direction from the prose around quoted
names and identifiers. It gives Fast an explicit target language and uses
examples outside the evaluation questions. It checks explicit source selections
against Oracle on each decision. Unscoped language summaries still use the
cache. New and reprocessed sources can flag minority-language passages,
including data cells in recognized tables. The heuristic looks for substantial
Han and Latin text and also recognizes short Han sentences ending in 。 in data
cells. It can miss other layouts. Source filters and retrieval cutoffs stay the same.

### What the 32-question trial measured

A historical test forced retrieval on synthetic questions with a local
Qwen 2.5 1.5B Fast model, starting a fresh model process for each planning call.
The table counts questions for which the passages selected for the writer
contained **all exact reference ranges**, including results after fallback.
Both model runs used the candidate's language checks.

| Question → source | Original query alone | Two-field Fast planner | Preview with first-turn translation only |
| --- | ---: | ---: | ---: |
| English → Traditional Chinese | 0/16 | 0/16 | 12/16 |
| Traditional Chinese → English | 7/16 | 7/16 | 14/16 |

Even with this option, the writer lacked at least one reference passage for
six questions. Four misses had accepted translations, including a change
from “ingestion queue” to “train delay”.
Language and literal checks cannot guarantee meaning or Taiwan spelling.
The trial did not measure Chat Auto, generated answers or citation correctness.
Use fresh journals and new questions for further comparisons. In historical
evaluations of the default prompt, report `cross-en-zh-01` and `cross-zh-en-01`
separately because their questions appear in its examples.

### Gemini subscription trial on 2026-12-24

**Keep Preview off by default.** Preview gained one verified reference citation
on Spruce and lost one on Cedar. Neither fact coverage nor verified gold
citation recall improved. This single paired run tested generated answers
under forced retrieval. It does not cover Auto mode or follow-ups.

| Question → source | Mode | Writer had passage | Fact matched | Verified gold citation | Language matched | Total p50 / p95 (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| English → Traditional Chinese | Default | 14/15 | 13/15 | 14/15 | 15/15 | 10.224 / 14.328 |
| English → Traditional Chinese | Preview | 14/15 | 13/15 | 14/15 | 15/15 | 10.615 / 12.577 |
| Traditional Chinese → English | Default | 15/15 | 15/15 | 15/15 | 15/15 | 10.798 / 22.471 |
| Traditional Chinese → English | Preview | 15/15 | 15/15 | 15/15 | 15/15 | 10.469 / 17.708 |

The table excludes the two `*-01` prompt examples. Both modes passed all four
checks on each example. Across all 32 questions per mode, each matched 30
facts, cited 31 verified reference passages and passed all 16 Traditional
Chinese script checks. All 143 quotations matched the cited source text.
In the default run 31 of 70 citations overlapped a reference range, versus
31 of 73 with Preview. Averaging precision per answer instead gives 52.45%
and 58.78% respectively. Extra citations often supplied background. Median
total time was 10.426 s with defaults and 10.645 s with Preview.

- The default plan timed out on `cross-en-zh-15`. Preview translated it and
  found the delivery date. On `cross-en-zh-02`, Preview's accepted translation
  retained “Cedar” and the writer missed the 青杉 failover target.
- Both Ibis answers correctly gave the limit of three attempts but missed
  the literal fact spellings. Conversely, both modes quoted the right figures
  on `cross-zh-en-02` and `cross-zh-en-07` while questioning the project match.
- Both modes abstained on all six negative controls. Each cited the derived
  summary on all four derived-only questions, explicitly disclaimed original
  support and counted none as independent evidence. Neither mode cited a
  derived source on any cross-language question.

[Per-question scores and timings](../eval/results/agy-20261224.csv) use
milliseconds, binary indicators and blank cells for absent measurements.
Reproduce on the 48-document Oracle ONNX notebook in §3 with an `agy` CLI
profile named `agy` for Fast and Chat, `gemini-4-carbon-low`, effort `low`,
and the default eight-second planning deadline. Run `glm eval answers` with
`--model agy --category cross-en-zh,cross-zh-en --context-mode retrieval`
and a fresh output for each mode. Run defaults first, enable both flags
and refresh all sources before Preview. The negative controls used
`run_answers` with the first four `derived-only` and first two `unanswerable`
questions per mode.

The trial attempted 157 model turns. The comparison used 128 for cross-language
answers and 24 for controls. Five preliminary turns
used `gemini-4-carbon-high` for one readiness reply and two planner/writer pairs
on the prompt examples. Both preliminary plans and one default comparison plan
timed out. The other 154 turns reported success.
