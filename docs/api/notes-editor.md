# Notes editor

Notes remain `sources(kind='note')` with UTF-8 Markdown ingestion BLOBs. There is
no editor document JSON, browser draft store, or second persistence service.
Apply migration `070_notes_attachments.sql` before starting API/worker processes.

All routes below are under `/api/v1/notebooks/{nb}`. Reads require `read`, writes
require `write`; browser writes use the existing session cookie and
`X-GLM-Request: 1`. Errors use `application/problem+json`.

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/notes` | `q` (title or indexed body substring), `sort=updated\|title\|oldest`, `limit=1..200`, numeric `cursor`. Pinned notes first. Returns `{items,next_cursor}`. |
| POST | `/notes` | `{title?,text,provenance?,creation_key?}` (nullable `title` preserves an untitled note without synthesizing a fallback string) → 202 exact Markdown snapshot. Creates a distinct note, including “keep both”; retrying the same optional creation key returns the same note. Enqueues `source.ingest`. |
| GET | `/notes/{id}` | `{id,title,text,metadata,provenance,status,updated_at,base_version,revision}`. Reads the latest submitted raw Markdown even before indexing; falls back to source-version text for legacy notes without raw bytes. Version, revision and text are read in one statement. |
| PUT | `/sources/{id}/text` | Existing `{text,title?}` plus optional `base_version` and `base_revision`. Version conflict → 409 with `current_version` and `current_revision`. The editor sends both. |
| PATCH | `/notes/{id}/pin` | `{pinned:boolean}` merges `metadata.notes_pinned`; does not ingest or change text. |
| POST | `/notes/passages` | Existing search request → `{items:[{source,chunk,url,...}],next_cursor:null}`. Addresses honor `GLM_PUBLIC_URL`. |
| POST | `/notes/ask` | Existing ask request → `{markdown,provenance:"derived"}`. Uses the existing process-wide Answers service and generation limit. No connection is held during model calls. |
| GET | `/notes/config` | `{public_url}` for constructing portable source-viewer quote links. |
| POST | `/notes/references` | `{urls:[...]}` (at most 500) → `{items:[{source_id,title,url,available}],next_cursor:null}`. Resolves source titles in one SQL statement. |
| GET | `/notes/citing/{source_id}` | Up to 200 notes with matching citation links in their current indexed Markdown; newly queued text appears after ingestion. |
| POST | `/notes/attachments` | Multipart `file` → 201 `{id,url,filename,media_type}`. Does not create a source. |
| GET | `/notes/attachments/{id}` | Authenticated bytes, private/no-store, nosniff, sandbox CSP. Recognized PNG/JPEG/GIF/WebP signatures may display inline. Other files download as attachments. |

`base_version=0` denotes a source with no published version. `base_revision` is
an opaque SHA-256 fence over the latest ingestion job ID and source title. It closes the race between accepted edits
and worker publication. The source row is locked through comparison and enqueue.
Version-only clients receive a conflict while a newer request is pending,
processing, or failed. Omitting both fields preserves the existing unconditional
API behavior for external clients. The editor can safely rebase when only its own
worker publication changed the version and the saved raw Markdown is unchanged.

Managed sources still reject writes with `409 source_managed`; they open in a
reading view. Pinning is local notebook organization and is permitted for them.

## Portable Markdown

A citation is an ordinary link:

```markdown
[1](/n/research/passage?source=SOURCE_ID&version=2&start=1&end=3)

> 😀𠮷
>
> — [Source title](/n/research/passage?source=SOURCE_ID&version=2&start=1&end=3)
```

The passage route opens a pinned historical version and highlights `[start,end)`.
Offsets are Unicode code points over the stored source-version text. They are
never computed from JavaScript UTF-16 indexes. Absolute addresses use the same
path under `GLM_PUBLIC_URL`. Markdown serializers may escape `&` as `\&`; this
remains an ordinary Markdown link and is understood by the notes reader.

Model insertions and saved answers include `<!-- glm:derived -->` and a visible
bilingual authorship label. Saving such Markdown sets the whole note to
`provenance='derived'`, conservatively excluding mixed model/human notes from
independent evidence. Provenance is sticky after the marker is removed.

Attachments live in `note_attachments`, with their own Oracle BLOB, filename,
type, size and timestamp. This avoids tying their lifetime to ingestion or Joplin
BLOB garbage collection. They are notebook-scoped and retained when a referencing
note is deleted; there is no attachment garbage collector in this feature.

## Process settings

- `GLM_PUBLIC_URL`: optional public base address (including any deployment prefix).
- `GLM_NOTES_ATTACHMENT_MB`: attachment size limit, default 20 MiB, range 1–200.
  The existing `GLM_MAX_UPLOAD_MB` limit also applies to multipart parsing.

Normal note edits use the existing `source.ingest` job, payload and dedupe key.
`metadata.notes_create_key` is the unique request key for retrying creation.
No new job kind, scope or background service is introduced. The existing worker
is required for retrieval and Joplin write-back.
