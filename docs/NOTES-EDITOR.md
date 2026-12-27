# Write notes

Open **Notes** in a notebook, or use its notes panel beside the conversation.
Create a note and type normally. Type `/` for blocks, tables, code, math, to-dos,
images, citations, quoted passages or a notebook answer. Drag block handles to
reorder blocks. Select text for formatting. **Markdown** edits the underlying text
directly, including imported extensions that appear as literal blocks.

Edits save automatically after a short pause. The status shows whether changes
are saved, saving, offline or in conflict. Keep the tab open while offline and
use **Try again** after reconnecting. Switching notes flushes edits first. If two
people change a note, **Keep mine** retries against the latest revision, **Take
theirs** loads the other version, and **Keep both** saves your text as a copy.

Use **Insert citation** to search passages. A citation opens the exact source
version and character range. **Quote in note** in a source viewer inserts or
copies a quoted passage with its citation. **Sources cited here** and the source
viewer's **Notes that cite this** connect the two. Newly ingested notes become
searchable after the worker processes their jobs.

Drop or paste files into the editor, or use **Attach file**. Files stay in the
notebook database and do not become sources. Images display inline; other files
are links. Downloads require notebook access. Configure `GLM_PUBLIC_URL` so
citations and attachments have absolute addresses when used in other clients.

Notes managed by Joplin or another application open in a reading view. Edit them
in that application. A model answer inserted into a note marks the entire note
as derived, including its human-written portions, to avoid counting model text
as independent evidence.

The stored format is Markdown only. Opening does not save. Unchanged top-level
blocks retain their original bytes; edited blocks use a stable serializer.
Footnotes, HTML and unsupported extensions are preserved as inert literal blocks,
with full editing available in Markdown mode. Joplin `:/id` resource links retain
their Markdown but are not resolved to browser images by this editor.

Browser unload delivery is best effort: a forced close, crash, or offline shutdown
cannot guarantee a network save. There is no disk/browser draft persistence.
Drafts remain in memory while this tab is open, including when the workspace
replaces its notes panel, and are cleared when the session signs out.

API contracts and configuration: [notes-editor API](api/notes-editor.md).
Dependency versions and licenses: [inventory](notes-editor-licenses.md).
