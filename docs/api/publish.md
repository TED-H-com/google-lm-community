# Publisher API

A publisher can submit documents to one notebook and observe only its own safe receipts.
It cannot read sources, search, ask questions, inspect jobs, sign into the browser, use DAV,
MCP or the OpenAI-compatible API. Use HTTPS outside a trusted local connection.

## Credentials and namespaces

An owner or token administrator creates a notebook-local token:

```sh
uv --directory server run glm token create research --name curator-publisher --scope ingest --producer curator
```

Or use the tokens API with owner or `tokens` authority:

```http
POST /api/v1/notebooks/research/tokens
Authorization: Bearer <administrator-token>
Content-Type: application/json

{"name":"curator-publisher","scopes":["ingest"],"producer":"curator"}
```

The 201 response contains `token` (the secret, shown once) and `record` (including
`producer:"curator"`). Secrets begin with `glmi_`. Do not remove the prefix.
Ingest must be the only scope; a producer is required. Other scopes cannot have a producer.
Names match `[a-z][a-z0-9_-]{0,63}`. Tokens created for the same producer share documents
and receipts. Rotate by creating another token in that notebook with the same producer.

An owner can also mint one shared `glmi_` credential across multiple notebooks (or copy an
existing publisher grant to additional notebooks) using the owner agent-tokens API or CLI:

```sh
uv --directory server run glm agent-token create --name curator-shared --kind publisher --producer curator --notebook research --notebook archive
uv --directory server run glm agent-token grant <TOKEN_ID> --from research --to third --name curator-shared --scope ingest --producer curator
```

Each granted notebook resolves or creates its own local producer namespace (`publish_producers.id`),
storage cap, pending limit, receipts, and owner holds independently. Rotate a shared publisher
credential in two steps: create a new publisher credential with the same grants (`POST /api/v1/agent-tokens`
or `glm agent-token create --kind publisher`), update the curator, and revoke the old credential
(`DELETE /api/v1/agent-tokens/{id}/grants` or `glm agent-token revoke <ID> --all`). `PublisherGate`
continues to restrict `glmi_` credentials strictly to `GET /api/v1/notebooks/{nb}/publish/documents`,
`/api/v1/notebooks/{nb}/publish/documents/{doc_key}`,
`/api/v1/notebooks/{nb}/publish/receipts/{receipt_id}`, and `GET /api/v1/notebooks/{nb}/publish/producer`;
they cannot call `/api/v1/me/notebooks`, `/api/v1/search`, `/api/v1/agent-tokens*`, `/api/v1/session`,
DAV, MCP, or OpenAI endpoints.
An exact match with the configured owner token (read with surrounding whitespace ignored) takes
precedence over the `glmi_` prefix and retains owner authority.

若憑證與已設定的擁有者權杖（忽略前後空白）完全相同，系統會先識別擁有者，而不依 `glmi_` 前綴限制其擁有者權限。

A producer can inspect its own local name, attestation capability, and the notebook's durable
restore id (no limits, source IDs, or notebook metadata are returned):

```http
GET /api/v1/notebooks/research/publish/producer
Authorization: Bearer glmi_<secret>

HTTP/1.1 200 OK
Cache-Control: no-store
Content-Type: application/json

{"name":"curator","can_attest":false,"restore_id":null}
```

`restore_id` is `null` in a notebook database that has never completed an archive restore, and a
26-character ULID after a restore completes. Each completed restore of the notebook records a new
`restore_id` after the archive's tables are loaded (never copied from an archive, and never changed
by backups, nor by a failed or cancelled restore on its own). Clearing a restore mark after the
archive was loaded (`glm archive restore-clear`) records the id of the restore it clears, because the
notebook then holds the restored data; clearing a mark before any data was replaced leaves the id as
it was. When `restore_id` changes, the producer re-reads the state of its
documents before it writes.

The examples use `P=/api/v1/notebooks/research/publish`.
Every publisher response has `Cache-Control: no-store`; no response contains a source ID,
job ID, source title/text, extracted metadata, raw exception or another producer's counts.
Opaque receipt IDs are not source IDs. Identical content elsewhere never makes a submission
adopt an existing source or change its response. Timing isolation is not promised.

## Submit text

`doc_key` matches `[A-Za-z0-9][A-Za-z0-9._~-]{0,199}`, is case-sensitive and belongs to
the credential's producer. It cannot contain slashes; use a stable public identifier.

```http
PUT /api/v1/notebooks/research/publish/documents/article-42
Authorization: Bearer glmi_<secret>
Content-Type: application/json

{"expected_version":null,"provenance":"original","title":"Field report",
 "media_type":"text/markdown","text":"A human-authored observation.",
 "origin_url":"https://example.org/reports/42",
 "producer_metadata":{"revision":"r1"}}
```

```http
HTTP/1.1 202 Accepted
Cache-Control: no-store
Content-Type: application/json

{"receipt":"01K00000000000000000000001","version":1,"accepted":true}
```

`expected_version` is always required: null means the key must not exist. An integer from
1 to 9 999 999 999 (inclusive) means
the caller expects that accepted publisher revision. It is separate from the evidence version:
acceptance advances it even if extraction later fails or produces the same evidence text.
A PUT with `expected_version` 0 is refused with 422 `invalid_publish_request` on every key
and stores nothing.

`provenance` is required, with no default: `original` for independent evidence or machine
conversion of it; `derived` for model-authored material. Text requires `text/markdown` and is
stored as a UTF-8 blob. Title is required, nonblank, at most 1000 characters/4000 UTF-8 bytes.
Media type is required, at most 255 ASCII characters, without parameters.

`origin_url` is optional HTTP(S), at most 2000 characters/4000 UTF-8 bytes, without embedded
credentials. It is recorded for display and citations and **never fetched**. There is no URL
input variant. Learning and URL watches never refresh or adopt publisher-owned sources:
only the producer approves new content. An origin URL never suppresses or deduplicates a watch
candidate; watches may discover independent sources at that URL. Owner reprocessing uses the
retained bytes and media type of the last accepted revision only, never a failed or cancelled one.
A publisher source with no accepted revision returns 409 `source_raw_missing`, and bulk
reprocessing skips it. While a publisher revision is pending, reprocess/refresh returns its
existing job; bulk reprocessing counts it as already queued.

Optional `producer_metadata` is an object limited to 4096 canonical UTF-8 bytes, depth 4 and
64 keys in total, with finite JSON numbers. It is stored under `metadata.producer_metadata`;
it cannot replace system/extraction metadata.

Optional `approved` is a boolean (default `false`):

- `approved: true` with `provenance` other than `"derived"` returns 422 `publish_approval_invalid`.
- `approved: true` when the producer's `can_attest` capability is `0` returns 403 `publish_attestation_forbidden`.
- When `approved` is `false` or absent, it is omitted from the stored declaration and from the
  idempotency fingerprint so existing replays keep their fingerprints. When `approved` is `true`,
  it is part of the stored declaration and fingerprint, so adding or removing attestation on an
  unchanged note is accepted as a new revision (keeping the same source version `v` when extracted
  text does not change).
- When the worker applies a revision to a `derived` source at current version `v`:
  1. If the revision declared `approved: true` and the producer still has `can_attest = 1`, the
     source is approved at `v` with `approved_via='producer'` and `approved_by='producer:<name>'`
     (unless already approved at `v` — whether by the owner or by the producer — in which case
     the approval fields and approval audit do not change). Processing the revision still updates
     the source title and `updated_at` and writes the revision's own audit row.
  2. If the revision did not attest (or `can_attest` was revoked while the revision waited, which
     also logs `publish.attestation_revoked`), any existing approval is cleared unless it is the
     owner's approval of that same version (`approved_via='owner'` and `approved_version=v`).
     An owner who wants their own approval (`approved_via='owner'`) in place of a producer's
     attestation withdraws it (`DELETE /sources/{id}/approve`) and approves again (`POST /sources/{id}/approve`).
  3. The owner's withdrawal of a producer's attestation (`DELETE /sources/{id}/approve`) lasts
     until that producer's next applied revision that attests (`approved: true`). A replay of the
     same declaration does not bring the approval back, and a reprocess (`POST /sources/{id}/reprocess`
     or `/sources/reprocess?all=true`) does not either. The lasting levers are the capability
     `can_attest` (`PATCH /producers/{producer}`) and the review upstream.

Unknown declaration fields are refused.

## Submit bytes

Send exactly one `document` JSON part and one `file` part. The descriptor has the same fields
as above except `text`; the filename is not identity. Kind becomes `file`, rather than `text`.

```sh
curl -X PUT "$BASE/api/v1/notebooks/research/publish/documents/report-pdf" \
  -H "Authorization: Bearer $PUBLISH_TOKEN" \
  -F 'document={"expected_version":null,"provenance":"original","title":"Report","media_type":"application/pdf","origin_url":"https://example.org/report.pdf"};type=application/json' \
  -F 'file=@report.pdf;type=application/pdf'
```

No session is held while receiving the upload. Multipart data uses a request-local disk spool,
closed on success, error or disconnect. The descriptor is capped at 16 KiB, part headers at
8 KiB, and total wire bytes at the submission limit plus 64 KiB (also applies to JSON).
The spool streams into a temporary LOB before the notebook write lock is taken.
Kind and provenance cannot change within an incarnation; retract and recreate, or use a new key.

## Status, replacement and retry

```http
GET /api/v1/notebooks/research/publish/receipts/01K00000000000000000000001
Authorization: Bearer glmi_<secret>

HTTP/1.1 200 OK

{"receipt":"01K00000000000000000000001","version":1,"state":"ready","failure":null,
 "content_sha256":"9ee16d2866b06112bae5b5b745817889822aea7561689d40819fe856ca2b4d8e","chars":29}
```

`GET P/documents/article-42` returns the current revision's status with one additional
boolean, `approved`. Both this endpoint and the document list report `true` only
when the owner or an attesting producer approved the source's current evidence
version. A newer unapproved version, a retraction or a missing source gives
`false`. Receipts omit this field.

文件狀態與文件清單都會回傳布林欄位 `approved`。只有擁有者或具核准權限的發布者
已核准來源的目前證據版本時，值才是 `true`。新版本尚未核准、文件已撤回或沒有來源時，
值為 `false`。回執不含此欄位。

When the receipt has an evidence version, document and receipt status, list entries
and successful PUT replays include two more fields. `content_sha256` is the lowercase
SHA-256 digest of the full extracted text encoded as UTF-8. `chars` counts Unicode
code points. Both refer to the evidence applied by that receipt, including when a
later revision reused the same evidence or the owner changed the source. The
publisher `version` remains the accepted revision. No pair is returned before
ingestion, for failed or retraction receipts, or after that evidence is purged.

回執已有對應的證據版本時，文件狀態、回執狀態、清單項目及重送 PUT 的成功回應
都會附上該版完整擷取文字的 UTF-8 雜湊 `content_sha256` 與碼點數 `chars`。
`version` 仍是發布修訂號。尚未產生證據版本或該版已清除時，兩欄皆省略。

States are `queued`, `processing`, `ready`, `failed`, `cancelled`, `retracted`, `blocked`.
A missing receipt/key and one belonging to another producer return the same generic 404.

Replace it with `PUT P/documents/article-42` and, for example:

```json
{"expected_version":1,"provenance":"original","title":"Field report",
 "media_type":"text/markdown","text":"A corrected human-authored observation.",
 "origin_url":"https://example.org/reports/42","producer_metadata":{"revision":"r2"}}
```

A new acceptance returns revision 2 and a new receipt. Successful ingestion applies staged
title/origin/media/metadata with the new evidence; failure retains the previous successful
evidence. Historical evidence text and Unicode citation ranges remain resolvable.

A stale request returns 409 with only this key's current revision:

```json
{"type":"about:blank","title":"Publish conflict","status":409,
 "code":"publish_version_conflict","current_version":2}
```

Decode `current_version` as nullable. It is null when the key is absent and PUT supplies a
positive `expected_version`. DELETE of a key that has no document is not that conflict: with
`expected_version` of 1 or more it is 404 `not_found`, and with `expected_version` 0 it is
the fence under retraction.

If a response is lost, resend the **identical body with the identical `expected_version`**.
Do not advance the expected revision just to recover that response.

For idempotency, a fingerprint covers the complete declaration and input bytes, excluding CAS.
PUT and DELETE take an optional Boolean query parameter `fence`. It defaults to false, and the
server uses the parsed Boolean: `false`, `0`, `no`, and `off` are false. Without the parameter,
or with it false, the answers below are unchanged.

- If expected_version is exactly one behind the current revision and its fingerprint matches
  that revision's accepted PUT, return that revision's 202 acknowledgement, even while pending
  or after failure. A replay includes the evidence fields once available. Null is one behind revision 1. This recovers a lost response. `fence=true`
  does not remove this replay.
- If expected_version matches the current **ready** revision and the fingerprint matches,
  return its original receipt, with no new revision or job. `fence=true` removes this replay
  only. The same request is then accepted as the next revision, unchanged content included,
  and finishes `ready` like any revision. Its acknowledgement `version` is greater than
  `expected_version`. The same request again, with `fence=true` and `expected_version` one
  behind that new revision, returns the new receipt.
- Every other stale PUT conflicts. Historical retries do not replay after later revisions.
  Changed metadata/title/origin is a changed declaration, even with identical bytes.
- A different submission while this key is unfinished returns `publish_in_progress`.
  After failure, send a new PUT with the current revision to try again. There is no `retry_of`.
  `fence=true` leaves a hold, `publish_in_progress`, and `publish_identity_conflict` as they are.

Worker retries use the same receipt. Receipt application commits with the evidence version,
so a worker restart after that commit cannot append the version twice.

## List documents

```http
GET /api/v1/notebooks/research/publish/documents?limit=100
Authorization: Bearer glmi_<secret>

HTTP/1.1 200 OK
Cache-Control: no-store
Content-Type: application/json

{"items":[{"doc_key":"article-42","approved":false,"receipt":"01K00000000000000000000001","version":1,"state":"ready","failure":null,
 "content_sha256":"9ee16d2866b06112bae5b5b745817889822aea7561689d40819fe856ca2b4d8e","chars":29}],"next_cursor":null}
```

`GET P/documents` returns `{"items": [...], "next_cursor": <string or null>}` with every document of
the calling producer in the notebook across all states (`queued`, `processing`, `ready`, `failed`,
`cancelled`, `retracted`, `blocked`), retracted and fenced documents included, and never returns
another producer's documents. Each item has the exact fields and values that
`GET P/documents/{doc_key}` answers for that key (`receipt`, `version`, `state`, `failure`, `approved`, and
optional `content_sha256` with `chars` and `"owner_changed": true`), plus `doc_key`. Items are ordered by `doc_key` in binary (Unicode
code-point) order and paged with keyset paging (`doc_key > cursor`, never `OFFSET`). `limit` defaults
to `100` (1 to 500); pass the opaque `next_cursor` of an earlier answer as `cursor` until
`next_cursor` is `null` on the last page. After `restore_id` on `GET P/producer` changes, a producer
reads every page of `GET P/documents` before any write so it learns the current version and state of
every document it owns in the restored notebook, including documents its local state file has
forgotten.

## Retraction and owner holds

```http
DELETE /api/v1/notebooks/research/publish/documents/article-42?expected_version=2
Authorization: Bearer glmi_<secret>

HTTP/1.1 200 OK

{"receipt":"01K00000000000000000000003","version":3,"accepted":true}
```

Retraction cancels/fences pending work and soft-deletes the source. Existing chats retain their
citation snapshots, but citations become unavailable; passage/content reads stop resolving.
Owner purge/retention may later remove bytes and versions; namespace tombstones and receipts survive.
Repeating DELETE with revision 2 or 3 returns that retraction receipt until another revision exists.
`fence=true` removes only that replay of the current revision. DELETE of this retracted document
with `expected_version=3` then writes a new retraction at revision 4, and the acknowledgement
`version` is greater than 3. DELETE with `expected_version=2` remains the replay of revision 3,
with or without the parameter.
PUT with expected_version 3 creates revision 4 with a new source incarnation; old citations stay
unavailable. There is no restore flag.

A publisher that sent a first PUT for a key and got no answer cannot tell whether the request
will still be applied. DELETE with `expected_version=0` is the fence for that key when it has
no document: the server creates a retracted revision 1 with no source, so a later first PUT can
only conflict. The receipt's operation is `retract` and its state is `retracted`. The answer is
the acknowledgement of any retraction, with `version` 1. Nothing is ingested and no bytes are
stored, so a producer at its storage cap can still fence. The audit row is `publish.retract`.
GET of the key or of the receipt reports version 1 and state `retracted`, and does not include
`owner_changed`. After the fence the key is an ordinary retracted document: a PUT must send
`expected_version` 1 and is ingested as revision 2, a PUT with null
`expected_version` is 409 `publish_version_conflict` with `current_version` 1, a PUT with
`expected_version` 0 is refused with 422 `invalid_publish_request` on every key, and a repeated
DELETE with 0 or with 1 returns the same receipt and writes no second retraction. This DELETE
does not use the `fence` parameter, and the parameter does not change it. A DELETE with
`expected_version` of 1 or more for a key that has no document is 404 `not_found`, the same
body as a key belonging to another producer. When the key already has a document,
`expected_version` 0 follows the retraction rules: a hold is reported first, a document at
revision 1 whose last operation is a retraction returns that receipt, and anything else is
409 `publish_version_conflict` with the current version. A fence and a first PUT for the same
key take the notebook lock, as two first PUTs do, so exactly one of them creates the document.

Owner text replacement, deletion or purge places a sticky hold. Subsequent PUT/DELETE returns
409 `publish_owner_modified` or `publish_owner_deleted`, with the current publisher revision.
GET status instead returns `state: "blocked"` and `failure.code` `owner_modified` or
`owner_deleted`, **without** the `publish_` prefix. Neither token rotation nor a retry bypasses a hold.
Metadata edits, disable and same-byte reprocess do not create holds. Publisher writes preserve
the owner's inclusion choice, including when recreating an incarnation.

Read-authorized source detail/listings and CLI output include relational attribution:

```json
{"publisher":{"producer":"curator","doc_key":"article-42","control":"owner"}}
```

Control is `producer` when unheld and `owner` when held; ordinary sources have null attribution.
Only the owner can release a hold, using the current publisher revision:

```http
POST /api/v1/notebooks/research/producers/curator/documents/article-42/release
Authorization: Bearer <owner-token>
Content-Type: application/json

{"expected_version":3,"mode":"recreate"}
```

Returns 204. Use `resume` for a live edited source, `recreate` after deletion/purge.
Release does not write or restore content and invalidates old replay eligibility; send a fresh
PUT with the current revision. A wrong revision/mode conflicts.

When a receipt belongs to the document's latest revision, that revision is a `put`, and the owner
replaced or deleted the text after that revision was accepted (`hold_reason` is set or
`replay_allowed = 0`), the status body of `GET .../publish/documents/{doc_key}` and
`GET .../publish/receipts/{receipt}` includes `"owner_changed": true`. Otherwise the field is
absent. While held, the status is `state: "blocked"` with `"owner_changed": true`. After `resume`,
a revision that was `ready` remains `ready`; ingestion interrupted by the owner's change can end
`cancelled`. The flag remains until a new revision is accepted: a producer that sees it knows the
notebook no longer serves its revision as submitted and sends a fresh `PUT` with the current
revision once the hold is released (accepted as a new revision, not replayed, clearing the flag).
Receipts of older revisions and retraction receipts never carry `owner_changed`.

```sh
uv --directory server run glm producer release research curator article-42 --expected-version 3 --mode recreate
uv --directory server run glm token revoke research --producer curator
```

`DELETE /api/v1/notebooks/research/producers/curator/tokens` with owner or `tokens`
authority revokes every current token in the namespace (204). Already accepted jobs continue;
hold or retract a document to cancel them. Future tokens can reuse the namespace.

## Limits and errors

| Setting | Default | Meaning |
|---|---:|---|
| GLM_PUBLISH_MAX_UPLOAD_MB | 20 | Submission bytes, capped by GLM_MAX_UPLOAD_MB (normally 200) |
| GLM_PUBLISH_MAX_TEXT_MB | 16 | Extracted UTF-8 text before chunking/embedding |
| GLM_PUBLISH_MAX_STORED_MB | 2048 | Initial per-producer approximate stored-byte cap |
| GLM_PUBLISH_MAX_PENDING | 4 | Unfinished submissions per producer, configurable 1–4 |
| GLM_PUBLISH_UPLOAD_SECONDS | 60 | Whole PUT deadline |

MB settings use MiB (1024² bytes). Existing extraction safeguards also apply, including the
256 MiB/10000-entry archive expansion limit and configured OCR/extraction bounds.
At most one unfinished revision per doc_key is allowed.
JSON text exceeding the text cap is rejected at PUT time with 413 `input_too_large`, before
acceptance. Size is measured as UTF-8 bytes after the worker's text normalization (NFC,
normalized line endings and trailing whitespace). Exactly the limit is accepted, subject to
the separate submission-byte limit. Files are checked against this cap after extraction.

Storage accounting is **approximate**, computed at acceptance from the producer's own rows:
distinct raw references per source, historical text at four bytes per character, chunks with
an 8192-byte vector/index allowance each, 16 KiB per receipt and 4 KiB per source.
Acceptance adds submitted bytes plus 20 KiB. Soft deletion gives no credit; purge removes owned
source storage. Another producer's identical blob gives no discount. Extraction can increase
usage beyond the admission estimate; subsequent changed PUTs are then refused. This is not a
physical Oracle segment quota or a guarantee against filling the 20 GB database. Audit growth,
shared indexes and other notebook features require owner capacity monitoring. There is no
rate bucket, reservation ledger, notebook-wide budget or receipt-count cap.

Change the cap or attestation capability for an existing producer (204):

```http
PATCH /api/v1/notebooks/research/producers/curator
Authorization: Bearer <owner-token>
Content-Type: application/json

{"max_stored_mb":3072,"can_attest":true}
```

At least one of `max_stored_mb` or `can_attest` must be supplied. Turning `can_attest` off leaves
already-applied approvals in place and revokes attestation for future or queued revisions.

```sh
uv --directory server run glm producer limits research curator --max-stored-mb 3072
uv --directory server run glm producer attest research curator --allow
uv --directory server run glm producer attest research curator --revoke
```

| HTTP code | Fixed error codes |
|---|---|
| 401 | unauthorized (no `glmi_` credential, wrong notebook, expired/revoked/invalid credential); a request without a `glmi_` credential gets it before any readiness check, never 503 |
| 403 | publish_attestation_forbidden (`approved: true` when `can_attest` is false); `insufficient_scope` when a `glmi_` credential is used on a method or route outside the publisher API allowlist, including owner routes such as `PATCH /producers/{producer}` and `POST .../release`, without opening a database |
| 404 | not_found |
| 408 | publish_timeout |
| 409 | publish_version_conflict, publish_in_progress, publish_identity_conflict, publish_owner_modified, publish_owner_deleted |
| 413 | input_too_large |
| 422 | invalid_publish_request, publish_approval_invalid, validation_error |
| 429 | publish_pending_limit, publish_storage_limit |
| 503 | publish_unavailable (no infrastructure diagnostics), notebook_configuration_unavailable (credential configuration is unavailable) |

If the notebook's credential configuration is unavailable, the API returns
`503 notebook_configuration_unavailable` without revealing variable names or file paths.

憑證設定無法使用時回傳 `503 notebook_configuration_unavailable`，不回傳變數名稱或檔案路徑。

Poll rather than resubmitting while unfinished. After 429, wait for completion/retraction or ask
the owner to adjust storage. Retry transient 503 with the same CAS/body, then inspect status.
Owner control additionally returns `publish_release_conflict` for an incompatible release mode.

A failed receipt uses only a fixed code:

```json
{"receipt":"01K00000000000000000000002","version":2,"state":"failed",
 "failure":{"code":"extraction_failed"}}
```

Allowlisted failure codes: `input_too_large`, `unsupported_media`, `extraction_failed`,
`processing_failed`, `cancelled`, `owner_modified`, `owner_deleted`. No fetched URL
failure codes exist. Raw worker diagnostics remain owner-readable through existing interfaces.

Acceptance, replay, successful application, conflict, rejection, retraction, owner hold/release,
limit changes and bulk revocation are audited with identifiers and fixed codes, never publication
content, titles, origin URLs, fingerprints or producer metadata. Archive restore carries namespaces,
receipts and holds independently of credentials; credential-free restore requires fresh tokens.

The existing `write` scope remains unchanged and is not a confidentiality boundary.
Use exclusive `ingest` credentials for publishers.

## Client checklist

- JSON PUT requires `expected_version`, `provenance`, `title`, `media_type`, `text`;
  optional keys are `origin_url`, `producer_metadata`, and `approved`. Multipart requires `document`
  and `file` parts; `document` has the same declaration keys except `text`. There is **no `kind`
  request field**. Unknown keys are refused.
- `expected_version` must always be present: null means create, otherwise use an integer from
  1 to 9 999 999 999. DELETE takes `expected_version` as a required query parameter and no body.
  `0` fences a key that has no document. `1` to `9 999 999 999` name a revision. A DELETE of a
  key that has no document with one of those revisions is 404 `not_found`.
- PUT/DELETE success includes `receipt`, `version`, `accepted`. GET status includes
  `receipt`, `version`, `state`, `failure` and optionally `owner_changed: true`.
  Document status also includes `approved` on every item. Receipts omit it.
  Failure is null or exactly `{"code": "..."}`. Accept the pair `content_sha256`
  and `chars` on status and replayed acknowledgements when evidence exists.
  GET `/producer` keys are exactly `name`, `can_attest`, `restore_id` (a 26-character ULID or
  `null`); when `restore_id` changes, the producer re-reads the state of its documents before it
  writes.
  Problem responses have `type`, `title`, `status`, `code`; conflicts also have `current_version`,
  which may be null. There is no `kind` response field. A fenced key's status is version 1,
  state `retracted`, and has no `owner_changed`.
- `GET /documents` (`limit` 1–500, default 100, and opaque `cursor`) lists every document of the
  calling producer in binary `doc_key` order (`retracted` documents included) as `GET /documents/{doc_key}`
  items plus `doc_key` until `next_cursor` is `null`; after `restore_id` changes, read every page
  before any write.
- Recover a lost response by replaying the identical body and identical expected revision.
  A matching ready revision can also be republished without making a new revision or job.
  `fence=true` on PUT or DELETE removes only that replay of the current revision: the request
  is accepted as the next revision, unchanged content included, and every such acknowledgement
  has `version` greater than its `expected_version`. Omit the parameter, or send a parsed false
  (`false`, `0`, `no`, `off`), and those answers stay as they are without it.
- Holds require owner release. PUT/DELETE use prefixed hold codes; GET failure codes are
  unprefixed. The real CLI shape is
  `uv --directory server run glm producer release research curator article-42 --expected-version 3 --mode recreate`.
  Use `--mode resume` for a live edited source. After release, send the current revision.
- Handle early 413 `input_too_large` for oversized JSON text as well as uploaded bytes; a
  rejected PUT creates no receipt or revision. Poll accepted receipts through processing to
  a terminal state.

## Client contract test

With cached server/client dependencies and exported `GLM_TEST_ADMIN_DSN`,
`GLM_TEST_ADMIN_USER`, `GLM_TEST_ADMIN_PASSWORD` for a **local dev Oracle** instance:

```sh
dev/publisher-contract.sh /path/to/curator-checkout
# Equivalent; deliberately not part of make check:
make publisher-contract TB=/path/to/curator-checkout
```

The script creates a throwaway `GLMT_` notebook, applies migrations, selects the deterministic
fake embedder, and starts the repo CLI API and worker on loopback. `GLM_PORT`, if set, reserves
the search range `GLM_PORT` through `GLM_PORT+9`; otherwise it chooses a free ephemeral port.
It mints the producer credential through the repo CLI and stores it in a 0600 file inside a
0700 directory, without printing it. It then runs the owner CLI command
`glm producer attest contract curator --allow` in the disposable notebook so clients
can exercise approved derived notes. Configuration and HOME are isolated in private disk scratch.

It runs the client's `make contract` with `BRAIN_TEST_GLM_URL`, `BRAIN_TEST_GLM_NOTEBOOK`,
`BRAIN_TEST_GLM_TOKEN_FILE`, the directory of `go` (from PATH, else `~/.local/go/bin`) prepended
to PATH, and umask 022.
The client checkout must provide that target; the harness performs no other client builds or
edits. It exits with the client's status, prints stages and safe server diagnostics, then stops
its processes, drops its schema and removes scratch even on failure or interruption. It never
reads operator configuration, contacts cloud services or manages Docker containers.
