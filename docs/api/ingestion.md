# Sources and ingestion

All routes are under `/api/v1/notebooks/{nb}`. Use a notebook bearer token with
`read` for GET requests and `write` for mutations, or the owner token. Errors use
`application/problem+json` with `status`, `code`, `title`, and `detail`.

| Method | Path | Request / result |
| --- | --- | --- |
| POST | `/sources` | JSON `{kind:"url",url,title?}` or `{kind:"text"\|"note",text,title?,media_type?,provenance?}`. Returns 202 `{source,job,duplicate:false}`, or 200 `{source,job:null,duplicate:true}`. Text media types are `text/markdown` (default) and `text/plain`. |
| POST | `/sources/upload` | Multipart `file` and optional `title`; returns the same envelope. The file streams through a bounded disk spool into an Oracle BLOB. Over-limit uploads return 413 `upload_too_large`. |
| GET | `/sources` | Newest first. Optional `kind,status,provenance,enabled,q` (literal case-insensitive title substring), `limit` (1–200, default 50), ULID `cursor`. Returns `{items,next_cursor}`. |
| GET | `/sources/{id}` | Source, current-version `stats`, and active ingest `job` while pending/processing. |
| PATCH | `/sources/{id}` | `title,enabled,refresh_policy,metadata`; metadata keys merge shallowly. |
| PUT | `/sources/{id}/text` | `{text,title?}` queues an edit; 202 `{source,job,duplicate:false}`. Only text/note kinds; 409 `source_managed` when `metadata.managed_by` is set. |
| DELETE | `/sources/{id}` | 204; soft-delete removes it immediately from retrieval. `purge=true` removes versions, chunks, vectors and unshared raw blobs. Purge also accepts an already soft-deleted ID. |
| POST | `/sources/{id}/refresh` | 202 `{job}`; URLs are fetched again, other sources reprocess retained raw bytes. |
| POST | `/sources/{id}/reprocess` | 202 `{job}`; rebuild from stored original bytes, including URL sources; 409 `source_raw_missing` if no original is retained. |
| POST | `/sources/reprocess?all=true` | 202 `{job}`; queue a resumable `notebook.reprocess` sweep of this notebook's sources. Requires `write`. |
| POST | `/sources/{id}/approve` | Owner only (`Owner`). JSON `{"version": <int>}` approves a `derived` source's current version (`approved_via="owner"`), returning 200 `Source`. If the source is already approved at that version — whoever approved it (`owner` or `producer`) — nothing changes: no column changes, `updated_at` does not change, and no audit row is written. An owner who wants their own approval in place of a producer's attestation withdraws it first (`DELETE /sources/{id}/approve`) and approves again. Returns 404 `source_not_found`, 409 `source_not_derived` (when `provenance == "original"`), or 409 `version_not_current` (when `version != current_version`). |
| DELETE | `/sources/{id}/approve` | Owner only (`Owner`). Clears approval idempotently and returns 200 `Source` (writing `source.unapprove` only when an approval was present). Withdrawing a producer's attestation lasts until that producer's next applied revision that attests (`approved: true`): neither a replay of the same declaration nor a reprocess (`POST /sources/{id}/reprocess` or `/sources/reprocess?all=true`) brings the approval back. The lasting levers are the capability `can_attest` (`PATCH /producers/{producer}`) and upstream review. |
| GET | `/sources/{id}/versions` | `{items,next_cursor:null}`; newest version first, including hashes, extractor, counts, UTC timestamps, `raw_released_at`, `is_current`. |
| GET | `/sources/{id}/content` | Optional `version,start,end` with an exclusive end and at most 200,000 code points. Supply `expected_notebook_id` when checking a [research citation](research.md). A different notebook at that slug returns 409 `notebook_identity_mismatch`. Returns `{source_id,version,start,end,total_chars,text,structure}`, where `structure` includes `format` (`"markdown"` \| `"plain"`), `open_fence` at `start`, and Markdown `sections:[{char_start,char_end,heading,path}]`. |
| GET | `/sources/{id}/raw` | Optional historical `version`; otherwise current version's original bytes, or latest retained upload if there is no version yet. Safe inline filename, `Accept-Ranges: bytes`, one HTTP byte range (206); invalid/multiple ranges return 416 with `Content-Range: bytes */N`. Returns 410 `source_raw_released` when a superseded URL version's original has been released by retention. |
| GET | `/sources/{id}/chunks` | Optional `version,limit,cursor`; ordinal order, `{items,next_cursor}`. Chunk text is named `text` on the wire. |
| GET | `/chunks/{chunk_id}` | Optional `neighbors` (0–5); `{chunk,before,after,source}` for current passages (404 when a chunk ID has been superseded or deleted). |

`Source` retains the foundation fields and adds
`approved: bool`, `approval: null | {version, at, by, via}` (`via` is `"owner"` or `"producer"`),
`stats:{char_count,token_estimate,chunk_count,raw_bytes}` and
`job:null | {id,state,progress}`. Whenever `sources` is inserted or updated and
`approved_version` does not match `current_version` (or `current_version` is null),
the database trigger `sources_approval_current` (`016_curation.sql`) automatically clears
all four `approved_*` columns. A chunk (`ChunkView`) includes `id,source_id,version,ordinal,
is_current,approved,text,heading_path,page_from,page_to,char_start,char_end,token_estimate`
(`approved` is `true` only when `provenance == "derived"` and the chunk's `version` equals
both `approved_version` and `current_version`; historical versions are never approved).
The owner can read `/api/v1/openapi.json` for complete typed response schemas.

Duplicates compare the live raw request (or the current version of sources without
an ingest request) or canonical URL, within the same provenance. An edited note's
historical bytes do not claim the identity of its new text. Derived content never
collapses into an original source. URL normalization removes fragments and default
ports and folds the host; it preserves meaningful path and query components.

## Shared job seam

In **one short transaction**, use `blobs.put`, `sources.create` (or reuse a source),
and `jobs.enqueue` with kind `source.ingest`, payload:

```json
{"source_id":"01…","raw_sha256":null,"media_type":null,"reason":"refresh"}
```

Reasons are `create|update|refresh|reprocess`. The dedupe key remains exactly
`source.ingest:{source_id}:{raw_sha256 or "fetch"}`. Notes/pasted text use a UTF-8
`text/markdown` or `text/plain` BLOB. A null hash fetches the source's `origin_uri`.
All callers, including direct foundation-store callers, receive request fencing
through `jobs.enqueue`; no extra API or payload fields are necessary.

Migration 010 adds `sources.latest_ingest_job` and `source_ingest_requests`, which
retain raw bytes for pending/failed/superseded requests. Enqueue serializes on the
source row and sets it pending. The handler checks the newest job and its live
worker attempt before every source write, then calls `sources.add_version` in the
same transaction. Retries of superseded jobs cannot change status or publish a
version. Same-key active jobs generally coalesce. If a queued job and a new request
for the same source and known bytes declare different media types, the queued job
is cancelled and a new job is enqueued under the same key. Running jobs and requests
without a known hash or a media type retain the existing dedupe behavior; explicit
reprocessing has the additional supersession rule described below.

同一鍵值的進行中工作通常會合併。若同一來源與已知位元組的排隊工作和新要求宣告了不同
媒體類型，系統會取消該工作，並以相同去重鍵建立新工作。執行中的工作及雜湊或媒體類型
未知的要求維持既有的去重行為；明確的重新處理另有下述取代規則。

When the latest ingest is cancelled or exhausts its attempts, a source still
pending or processing becomes failed. Any current version remains available;
published sources with an earlier version return to ready. A superseded job
cannot change the status of a newer request.

最新的擷取工作遭取消或用盡重試次數時，仍在等待或處理中的來源會變為失敗。
既有的目前版本仍可使用；已有先前版本的發佈來源會恢復為就緒。遭取代的工作
無法改變較新請求的狀態。

Extraction/network/model work has no open transaction. Progress is
`{stage,fraction,...}` with stages `fetch,extract,ocr,chunk,embed,save,ready`.
Embedding progresses in batches (default 16). The result includes version change,
chunk IDs, elapsed seconds, embedding seconds, warm-up probe seconds and measured
passages/second. A warm-up probe is timed separately; connection pools may already
be warm and a subsequent batch may use another pooled session.

URL fetches request an uncompressed response. If the server nevertheless sends
gzip or deflate, the response is decoded incrementally and the upload byte limit
applies to the decoded body. Stacked gzip/deflate encodings are supported; other
content encodings are rejected.

網址擷取會要求未壓縮的回應。若伺服器仍傳送 gzip 或 deflate，系統會逐步解壓縮，
並以解壓縮後的內容計算上傳位元組限制。支援多層 gzip／deflate 編碼；其他內容
編碼會遭拒絕。

XLSX extraction accepts at most 100,000 rows and 1,024 columns per sheet, one
million expanded cells per workbook, and 16 million characters of estimated
Markdown output. A source exceeding a limit fails ingestion with
`spreadsheet_limit_exceeded` in its status detail and job error.

XLSX 擷取每個工作表最多接受 100,000 列及 1,024 欄，每個活頁簿最多接受
100 萬個展開後儲存格及預估 1,600 萬個 Markdown 字元。超過限制時，來源擷取失敗，
狀態詳情及工作錯誤會包含 `spreadsheet_limit_exceeded`。

EPUB extraction accepts at most 64 MiB of decompressed chapter bytes and 16
million characters of extracted text per book. Each spine reference counts,
including references to a chapter already read; exceeding either limit reports
`epub_limit_exceeded`.

EPUB 擷取每本書最多接受 64 MiB 的解壓縮章節內容及 1,600 萬個擷取後字元。
每次閱讀順序的參照都會計入，包括已讀取章節的重複參照；超過任一限制時回報
`epub_limit_exceeded`。

Identical normalized text on an ordinary refresh records `last_checked_at` and
`metadata.last_checked_sha256` (plus `raw_sha256` in the job result), restores
ready status, drops the fetched bytes, and leaves the stored version's bytes,
media type, title and extraction record unchanged without adding a version or
embeddings. `reason:"reprocess"` instead reruns
extraction, chunking and embedding from the retained original, even for identical
text. The store atomically replaces that version's chunks and vectors using
`sources.add_version(..., replace_chunks=True)`; its default remains false for
existing callers. Identical text preserves the version, creation time and
`last_changed_at`. Reprocess recovers the original producer media declaration
from matching create/update ingest requests when available, so a former sniffing
error does not become the input type. Different extracted text creates the next version normally.
Readers retain the old passages until the replacement commits; failures roll back.
The job result includes `reprocessed:true`, `changed` (whether text changed), and
the replacement `chunk_ids`. Version-specific raw reads always return the bytes
that produced that version.

一般重新整理若正規化後的文字與目前版本相同，僅記錄 `last_checked_at` 與
`metadata.last_checked_sha256`（以及工作結果中的 `raw_sha256`），恢復就緒狀態並捨棄此次
抓取的位元組；已儲存版本的位元組、媒體類型、標題與擷取紀錄均保持不變，且不新增版本或向量。

Ogg and FLAC signatures are identified as `audio/ogg` and `audio/flac` respectively.
The detected type is sent to transcription and stored for the source and raw response.

Ogg 及 FLAC 檔案特徵分別辨識為 `audio/ogg` 及 `audio/flac`。辨識出的類型會傳送至
語音轉錄，並儲存於來源及原始檔案回應。

Saved citations resolve through source ID, version and Unicode character range;
they survive a same-text rebuild. Chunk IDs are replaced and are not stable across
reprocessing. Explicit rebuilds supersede a weaker same-key refresh/update job,
never cancel a queued or running ingest of newer bytes or a pending URL fetch (returning that pending job
instead), and coalesce concurrent rebuilds with the usual `source.ingest:{id}:{sha}` key.
Migration 017 records the first rebuild requester on that pending ingest. Changed text
already rebuilds the passages. If the text matches and the ingest skipped embedding,
the same transaction queues one rebuild of the retained original. The ingest result
names it in `reprocess_job_id`. A request arriving after the source save queues normally,
even if the worker has yet to mark the ingest complete.

已儲存的引用透過來源 ID、版本與 Unicode 字元範圍解析，因此在相同文字重新處理後仍可維持有效。
重新處理會替換段落 ID（段落 ID 不跨重新處理保持固定）。明確的重新處理會取代相同鍵值下較弱的
重新整理工作，但絕不會取消正在排隊或執行中且帶有較新位元組的擷取工作或待完成的網址抓取（而是直接回傳該待完成工作）。
遷移 017 會在待完成的擷取請求中記錄首位要求重新處理的人。若文字有變更，擷取時便會重建段落。
若文字相同且略過向量化，系統會在同一筆交易中排入一項以保留的原始檔重新處理的工作，
其識別碼記錄在擷取結果的 `reprocess_job_id`。若來源已儲存，即使擷取工作尚未標示完成，也會照常排入新工作。

`notebook.reprocess` reads sources in bounded pages and commits each child
`source.ingest` enqueue together with its resume cursor. Its progress shows
`stage`, `fraction`, `queued`, `skipped` and `already_queued`; missing originals/deleted sources are
skipped, and sources with a pending ingest of newer bytes are counted in `already_queued`. Completion means the sweep finished queueing; each child job reports its
own extraction/embedding progress and outcome. New sources beyond the snapshot's
upper ID are left to their own ingest requests. The parent dedupe key is
`notebook.reprocess`.

## Text, structures and embeddings

Normalization uses NFC, CRLF/CR to LF, removes trailing ASCII spaces/tabs on each
line, limits interior blank lines to two, and strips leading/trailing LF characters
(including a file's final newline). Markdown/plain text otherwise retain the
author's exact text: HTML examples, tags, underscores and Markdown punctuation are
not converted or escaped. Traditional Chinese and full-width characters are preserved. All offsets
are **Python Unicode code points**, including emoji and `𠮷`. Consumers using
JavaScript UTF-16 indices must convert. The API slices decoded CLOB text in Python,
never by Oracle's UTF-16 CLOB offset functions.

`structure.units` contains `{page,char_start,char_end}` with one-based pages;
`unit_kind` is `page|slide|sheet|chapter`. PDF structures also report
`pages_without_text`; XLSX structures report `sheet_names`. Audio/video/caption
structures use `segments:[{char_start,char_end,start_seconds,end_seconds}]`.

Chunks partition the entire stored text, with no overlap or omitted delimiters.
Sections follow ATX heading paths; fitting paragraphs, tables, lists and fenced
code stay together. Headings accompany following evidence; terminal headings join
the preceding passage. Sections under 40 estimated tokens join a neighbour when
the combined passage fits the model window. Joined passages use the heading path of the
section contributing the most body text. Heading-only documents fail clearly.

Oversized tables, lists and code prefer line boundaries; a table row is never
split. Other boundaries prefer sentences (Latin punctuation must precede whitespace
or end-of-text), Chinese clause marks, then whitespace. An unbroken oversized run
may split at code points. A table row may exceed the 300-token target up to the
hard model window; rows exceeding that window fail with a request to shorten or
split the row. Embeddings prepend a bounded title/heading header; stored
chunks and Oracle Text contain only exact source slices. The foundation estimator
budgets the complete prefix/header/body toward 300 tokens and below the embedder's
512-token window. A flagged embedding aborts ingestion. The real-model tests verify
tail influence on Chinese, English, mixed passages and a large intact table row.

Byte signatures select PDF, OOXML, EPUB, image and media types before text hints.
For decoded text, typed notes/text use their declared Markdown/plain-text type.
Producer-supplied HTML notes retain their explicit HTML type.
Uploads use known text extensions before the supplied media type. HTML-like text
inside Markdown does not change its type. Fetched URLs use the response media
type, with the exception that `text/plain` at a `.md`/`.markdown` path is Markdown.
URL query strings do not participate in extension matching. Only absent/generic
types without a known text extension use content guessing: HTML must start with
`<!doctype html` or `<html`, after an optional BOM, whitespace, XML declaration
or comments. HTML fragments need a declared HTML type or HTML filename.
Text tries UTF-8 and BOM-marked UTF-16 before strict whole-input detection with
charset-normalizer. HTML tries the HTTP charset, then meta declarations, before
detection. `metadata.encoding` records the codec used (including legacy Big5/CP950,
GB18030 and Shift_JIS); decoding never translates or changes the author's script.

HTML uses readability-lxml after removing navigation, sidebars, forms, cookie
banners and identified related/comment containers. It falls back to the cleaned
whole page if extraction retains less than 60% of its visible text, loses a heading,
list, table, code block or link, or omits an article from a multi-article page.
Markdown keeps those structures. Available page metadata is stored as `title`,
`author`, `site_name`, `published_at`, `language`, and `final_url`.
`metadata.extraction.extractor` identifies `readability` or `cleaned_page`.

PDF text extraction uses PDFium (`extractor=pdfium-v2`), with pypdf (`pypdf-v1`)
as a fallback on PDFium errors. Page maps and `pages_without_text` use the same
contract for both. PDF OCR and image understanding are off unless explicitly configured.
YouTube support is a best-effort public caption-track parser; it does not translate
captions.

Speech recognition and captions are conversions of original evidence and preserve
the source's provenance. They record
`metadata.extraction={method:"asr"|"captions"|"manual_captions",model:string|null}`;
ASR records its configured model, and caption tracks use null. The interface can
use this to label machine transcripts as potentially imperfect. Content authored
by a model (such as a saved answer) still requires `provenance=derived`.
If a producer supplies `metadata.extraction` with a `by` marker, for example
`{method:"ocr",model:"client-ocr",by:"joplin"}`, ingestion preserves that record
when reading the recognized text, including on reprocess. `ingestion.mark_derived`
remains available to producers for genuinely model-authored notes.

After extraction, `metadata.han_ratio` is the number of Han letters divided by all
Unicode letters (general categories `L*`), rounded to two decimal places. It is
omitted when there are no letters.
Supplementary-plane Han such as `𠮷` counts; punctuation, numbers and emoji do not.
Retrieval consumers can use this language hint to decide whether to search in a
second language. Existing sources receive these metadata fields when processed
again, including reprocess of older sources without the hint. Unchanged refreshes
retain existing passages; explicit reprocess replaces them while preserving the version.

Every extracted source resolves a non-null `title` before chunking and records its
source in `metadata.title_origin` (`given`, `document`, `heading`, `text`,
`filename`, `address`) in priority order: (1) a title given by a person or producer
(`given`), (2) the document's own title (`document`: HTML `og:title`/`<title>`, PDF
`/Title`, DOCX/PPTX/XLSX/EPUB core properties, rejecting empty values and placeholders
such as `Untitled`, `Microsoft Word - x.docx`, or bare temporary filenames), (3) the
first heading of extracted text (`heading`), (4) the first non-empty prose line cut at
a sensible boundary around 120 characters (`text`), (5) the uploaded filename without
its extension (`filename`), (6) the percent-decoded last path segment of the final URL
(`address`), and (7) the URL host (`address`). A `given` title is never replaced; a
derived title updates when a changed refresh or a reprocess finds a different title by
the same or a better rule.

When a Markdown pipe table (produced by `markdown-v2`, `plain-v2`, `csv-v2`,
`tab-separated-values-v2`, `html-v3`, `epub-v2`, `docx-v2`, `pptx-v2`, or `xlsx-v2`)
is split across passages, every continuation passage after the first records the table's
header in `chunks.anchor.table_header`:
`{"char_start": a, "char_end": b, "text": "<the header row and the delimiter row>"}`
(merged with any existing `anchor` keys such as caption time anchors). A split never
falls inside a row, and a passage never consists of the header alone. `embedding_text`
includes `table_header.text` after the `title > heading` context inside the model's
input window (bounded to 120 tokens, shortening the header if needed and never the rows).

PDF pages without an embedded text layer (`pages_without_text`) and standalone images
(`image/png`, `image/jpeg`, `image/webp`) are read with a vision model when a profile with
`vision = true` is configured in `models.toml` under `[defaults] vision = "<profile>"` (or
per-notebook in `notebook.settings.models.vision`). Pages are rendered by `pdfium` at 180 DPI
(capped at 2200 px on the long edge) and transcribed one page per model call with bounded
concurrency (`GLM_OCR_CONCURRENCY=2`), per-page exponential backoff retries
(`GLM_OCR_MAX_RETRIES=2`), per-page job progress, and no database connection held during
model calls. Sources exceeding `GLM_OCR_MAX_PAGES` (default 40) fail before calling the
model. Transcribed sources stay `provenance='original'` and record
`metadata.extraction = {"method": "ocr" | "text_extraction+ocr", "model": "<model>", "profile": "<profile>", "pages": [...]}`
(unless a producer-supplied `"by"` record is present, which takes precedence), with version
extractor `ocr-v1` (images) or `pdfium-v2+ocr-v1` / `pypdf-v1+ocr-v1` (PDFs).

JPEG bytes are identified as `image/jpeg` even when the supplied filename or media
type differs. Standalone images are limited to 12 million pixels, checked from the image header
before decoding. Oversized images fail with `image_pixel_limit_exceeded`.

即使提供的檔名或媒體類型不同，JPEG 位元組仍會辨識為 `image/jpeg`。獨立影像上限為
1,200 萬像素，會在解碼前檢查影像標頭。超過限制的影像會以
`image_pixel_limit_exceeded` 失敗。

## Re-embedding

`glm db reembed <slug> --embedding oracle_onnx` (or `fake`) queues
`notebook.reembed` with `{embedding:"oracle_onnx"}` and dedupe key
`notebook.reembed`. One rebuild should run per notebook. A dedicated connection
creates the vector table; vectors commit in bounded batches to the inactive set.
The job identity and previous-set ID live in set parameters. Retries find the same
set and resume missing current chunks. Before switching, the handler locks the
notebook and rechecks coverage, so concurrent ingestion cannot leave holes. Purged
chunks are filtered before writes. The previous set is dropped after the switch;
cleanup is retryable. After a rebuild ends permanently, a worker removes its target
if it is inactive, including after an expired final lease. A queued or running retry
keeps its partial target, and the active set is never removed by this cleanup.

重建作業永久結束後，工作程序會移除其未使用的目標集合，包括最後一次租約到期的情況。
排隊中或執行中的重試會保留部分完成的目標集合；此清理不會移除目前使用的集合。

`glm.embed.for_set(registry,slug,set)` constructs an embedder for a captured set.
Both it and `for_notebook` ignore internal rebuild bookkeeping parameters. Callers
must retain `embedding_set_id` when adding versions. Reprocessing is necessary if
preexisting chunks exceed a new model's input window.

## Settings and CLI

Feature settings live in `glm.ingest.settings.IngestSettings`:

| Environment variable | Default / purpose |
| --- | --- |
| `GLM_ANSWER_BILINGUAL_PREVIEW` | `false` (off). Preview workers record `metadata.planning_mixed_prose_v3` on new, changed or reprocessed sources. |
| `GLM_MAX_UPLOAD_MB` | 200; file, text and URL response limit in MiB |
| `GLM_ALLOW_PRIVATE_URLS` | false; `1` explicitly allows private addresses |
| `GLM_FETCH_TIMEOUT` | 30 seconds; total fetch deadline, including DNS and redirects |
| `GLM_FETCH_REDIRECTS` | 5 |
| `GLM_EXTRACT_TIMEOUT` | 120 seconds; extraction/transcription timeout |
| `GLM_EMBEDDING_BATCH_SIZE` | 16, allowed 1–64 |
| `GLM_KEEP_SUPERSEDED_ORIGINALS_DAYS` | 30; days to keep superseded raw bytes of `kind="url"` sources (`0` keeps them forever) |
| `GLM_OCR_MAX_PAGES` | 40; maximum pages rendered and transcribed via vision OCR per source |
| `GLM_TRANSCRIPTION_BASE_URL` | Unset; OpenAI-compatible API root, e.g. `https://host/v1` |
| `GLM_TRANSCRIPTION_MODEL` | Unset |
| `GLM_TRANSCRIPTION_API_KEY` | Optional endpoint credential |

The foundation's `GLM_SPOOL_DIR` must be on disk. Temporary files are removed when
the request finishes. URL fetching allows only HTTP(S), rejects credentials and
non-public DNS answers, pins the checked IP while preserving Host/TLS SNI, and
rechecks every redirect. It ignores proxy environment variables. The transcription
endpoint is trusted operator configuration, not a source-supplied URL.
All checked addresses are attempted in DNS order after transport failures, within
one total deadline; connect time is shared with the remaining addresses. Fetch
errors include HTTP status numbers, such as `HTTP 404`, without response bodies or
signed query strings.

```sh
glm source add mybook ./documents https://example.com/ --wait
glm source add mybook ./note.md --kind note --title '研究筆記' --wait
glm source list mybook --limit 20
glm source show mybook SOURCE_ID
glm source text mybook SOURCE_ID
glm source text mybook SOURCE_ID --text '更新內容😀𠮷' --wait
glm source refresh mybook SOURCE_ID --wait
glm source reprocess mybook SOURCE_ID --wait
glm source reprocess mybook --all
glm source maintain mybook --dry-run
glm source maintain mybook
glm jobs mybook --state running
glm jobs mybook --job-id JOB_ID
glm source rm mybook SOURCE_ID --purge --yes
glm db reembed mybook --embedding oracle_onnx
```

`glm source rm --purge` prints the source title and asks before deleting its history.
Scripts pass `--yes`. `glm source rm --purge` 會顯示來源標題並要求確認後才刪除歷史；腳本請加上 `--yes`。
Directory adds walk files recursively and skip file symlinks. `--wait` observes an
already-running worker for up to one hour and prints each source/job outcome, exiting
nonzero with the job's failure code and detail if a waited job ends in `failed` or
`cancelled` (including `source maintain`).
For a single source, `source reprocess --wait` follows any deferred rebuild and reports
its result within the same hour. 單一來源的 `source reprocess --wait` 會在同一小時的等候期限內
繼續等候延後的重建工作並回報結果。
For `source reprocess --all --wait`, the wait ends when the parent finishes queueing;
use `glm jobs` (optional `--limit`, `--cursor`) for child progress and failures.

## Retention, maintenance and storage sizing

- **Version text (`source_versions.text_content`) is kept forever** so every historical citation (`source_id`, `version`, `char_start`, `char_end`) remains resolvable.
- **Passages and vectors are an index over current versions.** When `sources.add_version` appends a new current version, non-current `chunks` rows of that source are deleted in the same transaction (cascading to vector tables).
- **Superseded originals of fetched URLs** (`kind="url"`) are kept for `GLM_KEEP_SUPERSEDED_ORIGINALS_DAYS` days (default `30`; `0` keeps them forever). Current-version originals, uploaded files (`kind="file"`) and notes (`kind="note"` / `kind="text"`) are never released while their source exists. When a superseded URL version expires, `ingest.maintain` sets `source_versions.raw_sha256 = null` and `raw_released_at = systimestamp`, and releases the content-addressed blob through `blobs.release(conn, hashes)` only if no foreign-key referrer in any table (`source_versions`, `source_ingest_requests`, `joplin_*`, etc.) still references that SHA-256. `GET /sources/{id}/raw?version=` on a released version returns `410 source_raw_released` (`"The original of this version is no longer kept; its text is."`).
- **`ingest.maintain` and `glm source maintain <notebook> [--dry-run]`**: `ingest.maintain` runs in resumable committed batches (reporting `passages`, `vectors`, and `originals` rows and bytes in `glm jobs`), removes any backlog of non-current passages/vectors, releases expired superseded URL originals, and optimizes `CHUNKS_TEXT_IDX` (`ctx_ddl.optimize_index` with bounded `maxtime`). It has one daily schedule per notebook; explicit maintenance requests have a dated dedupe key.
- **Notebook storage sizing**: history text grows with each changed version; current passages and vectors are replaced, and URL originals use a rolling retention window. A measured 341 KB HTML page yielding 208 KB of UTF-8 text costs about **76 MB/year of logical version text** at one changed version per day. Thirty retained originals add about **10.2 MB**. Allocated Oracle segments do not shrink when rows are deleted; freed blocks can be reused. Index and LOB allocation depend on churn and text and must be measured, not assumed to have zero growth. `glm db stats` reports actual storage. Compression is not enabled by this feature.

Retention starts when the next version was created, rather than when the old version
was first fetched. Migration 013 backfills `raw_content_sha256`, an immutable digest
that survives releasing the `raw_sha256` foreign-key reference. Text, content digest,
extractor, structure and creation time remain. Terminal URL fetch requests that
produced no new text version are also detached after the retention window; pending
requests and every remaining blob referrer protect their bytes. Migration 013 installs
the daily maintenance schedule in existing notebooks. Scheduled jobs use the shared
scheduler occurrence key; explicit CLI requests use `ingest.maintain:YYYY-MM-DD`.
A manual invocation may run again the same day. `--dry-run` reads without deleting or
locking rows. The estimate can change if another job modifies sources concurrently.
Daily maintenance uses FULL optimization only when the Text index has pending
deletions, with a one-minute `maxtime`; it never rebuilds the whole index.

PDF unwrapping preserves ordinary ASCII hyphens because geometry cannot distinguish
a broken word from a compound. Soft hyphens are removed when their original glyph
spelling can be recovered. PDFium substitutes U+0002 for both kinds, so a lazy pypdf
reference is used only to distinguish those glyphs; PDFium still supplies all text
and geometry. If the reference cannot be aligned, the hyphen is preserved. Character
geometry is mapped to the returned Unicode text, accounting for excluded glyphs.
Uncertain column/table-cell boundaries stay separated; no reading-order rewrite is
performed. Reprocessing changed extracted text creates a new version, preserving
historical text and citation ranges.

OCR checkpoints live in Oracle (`source_ocr_pages`, migration 014), keyed by source,
raw-content digest and conversion configuration. Each completed page commits in a
short fenced transaction; retry reuses it, including empty-page results. A failed page
cancels and joins concurrent reads. Checkpoints are removed atomically with successful
version publication, or by source purge. A process death between a provider response
and its checkpoint can still require repeating that one call. Changing the profile,
model, prompt or raw bytes starts a fresh conversion. No session spans rendering or
model calls. Successful page results never become independent derived evidence.

`metadata.extraction.page_methods` records each page as native text extraction or
OCR, with the extractor or profile/model respectively. The same extraction record is
stored in the version structure so the viewer labels historical recognized text
correctly; producer records with `by` still take precedence. The viewer identifies
the model/pages and explains that recognition can omit or invent text. The prompt
requires literal transcription, forbids additions/translation, treats page instructions
as content, and exposes no tools. Provider truncation/refusal is rejected. These guards
cannot establish transcription accuracy: compare with the original when available.
Pages are sent to the configured provider, which can be outside this machine.

The additional OCR settings are `GLM_OCR_CONCURRENCY` (2, maximum 8),
`GLM_OCR_MAX_RETRIES` (2) and `GLM_OCR_RETRY_BACKOFF` (0.2 seconds, exponential).
A retry sends only the failed page, at most three attempts by default. The output
limit is 4096 tokens per page; an incomplete response fails rather than publishing
partial text. Enable the capability explicitly, for example:

```toml
[profiles.reader]
provider = "cli"
runner = "codex"
model = "your-image-capable-model"
vision = true

[defaults]
vision = "reader"
```

Anthropic and OpenAI-compatible profiles accept images too. No profile is selected
for OCR automatically. The installed Codex runner documents `--image`; other CLI
runners are unavailable for OCR until an attachment mechanism is implemented.

### Preview: refresh language metadata without reprocessing

The Preview is off by default. To enable this command, set
`GLM_ANSWER_BILINGUAL_PREVIEW=true` in the CLI environment.
The [Preview's first-turn translation option](../EVALUATION.md#preview-bilingual-retrieval-planning)
uses `GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY` and is also off by default.
Refreshing metadata needs only the first setting.

For an existing source, run `glm source refresh-language NOTEBOOK SOURCE_ID`
using the notebook's configured database connection. It reads the current
stored text and updates only language metadata for search planning. It does not
fetch original bytes, call a model, or regenerate embeddings. Source versions
and citation ranges do not change.

Run the command again for sources edited while the Preview was off. It checks
the current text even when an older marker exists and returns `already_current`
without writing if the values match. Otherwise it returns `updated` on success.
The command skips disabled sources, sources without current text, and texts
longer than 1,000,000 characters.
If the source changes during calculation, the result is `changed`. Retry only
if you still want to classify the new current version. The command updates one
source at a time and does not perform a notebook-wide migration.

### Preview（試演）：只更新語言判斷，不重新處理來源

雙語檢索規劃預設關閉。請先在命令列環境設定 `GLM_ANSWER_BILINGUAL_PREVIEW=true`。
首輪只翻譯的試演選項 `GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY` 也預設關閉，更新來源時不需要開啟。

對既有來源執行 `glm source refresh-language 筆記本代號 來源ID`。這個指令只使用
Oracle 已保留的目前版本文字，不重新下載或擷取、不呼叫模型，也不重建向量。
版本和引用範圍不變。若在試演關閉期間編輯了來源，重新啟用後請再執行一次。
指令會核對目前版本的文字，判斷結果相同時不會寫入。來源停用、沒有文字或文字超過 100 萬字元時會跳過。
計算期間若有人更新來源則回傳 `changed`，不會覆寫新版。
