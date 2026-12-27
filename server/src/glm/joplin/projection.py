"""Project current item copies through the common source.ingest seam, never DAV bytes."""

import hashlib
import json
from typing import Any

from glm.db.sql import Connection
from glm.dto import SourceCreate, SourcePatch
from glm.joplin.format import Item
from glm.store import blobs, ingestion, jobs, notebook, publish_control, sources
from glm.store import joplin as store

DOCUMENT_EXT = frozenset(
    (
        "pdf doc docx xls xlsx ppt pptx odt ods odp rtf txt md csv tsv json xml html htm "
        "epub mobi azw azw3 fb2 mp3 wav m4a ogg flac mp4 mov webm mkv"
    ).split()
)


def document_type(item: Item) -> bool:
    media = item.props.get("mime", "")
    return (
        media.startswith(("text/", "audio/", "video/"))
        or item.props.get("file_extension", "").lower() in DOCUMENT_EXT
        or media in {"application/pdf", "application/epub+zip"}
        or "officedocument" in media
        or "opendocument" in media
    )


def ocr_id(resource_id: str) -> str:
    return f"ocr:{resource_id}"


async def project_ocr(
    conn: Connection,
    item: Item,
    row: dict[str, Any],
    reason: str | None,
    graph: "Graph",
    excluded: list[str],
) -> None:
    ident = ocr_id(item.id)
    text = item.props.get("ocr_text", "")
    if reason or not text or not document_type(item):
        old = await store.link(conn, ident)
        if old and old["source_id"]:
            if reason in {"encrypted", "locked"}:
                await store.purge(conn, ident, old["source_id"])
                await store.remove_ocr(conn, ident)
            else:
                if not text or not document_type(item):
                    await store.clear_ocr_extraction(conn, old["source_id"])
                await store.withdraw(conn, old["source_id"])
        return
    # Scanned PDFs may have no embedded text. Enqueue a separate OCR transcript so
    # ingestion does not need to understand Joplin metadata or run an OCR model.
    transcript = Item(
        ident,
        1,
        f"{item.title} [OCR]",
        text,
        {"source_url": f"joplin:{item.id}#ocr", "ocr_resource_id": item.id},
    )
    digest = hashlib.sha256(text.encode()).hexdigest()
    await store.catalog_put(conn, transcript, digest, row["actor"], origin="ocr")
    projected = await store.catalog_item(conn, ident)
    assert projected is not None
    await project(conn, projected, graph, excluded, False)


class Graph:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.items = {
            row["item_id"]: Item(**row["item_data"]) for row in entries if not row["deleted"]
        }
        self.entries = {row["item_id"]: row for row in entries}

    def folder(self, ident: str) -> tuple[str, str | None]:
        parts, seen = [], set()
        while ident:
            if ident in seen:
                return "/".join(reversed(parts)), "folder_cycle"
            seen.add(ident)
            item = self.items.get(ident)
            if not item or item.type != 2:
                return "/".join(reversed(parts)), "missing_folder"
            if item.unreadable:
                return "", "encrypted_folder"
            if item.number("deleted_time"):
                return "/".join(reversed(parts)), "trash"
            parts.append(item.title)
            ident = item.props.get("parent_id", "")
        return "/".join(reversed(parts)), None

    def tags(self, ident: str) -> list[str]:
        return sorted(
            {
                self.items[tag].title
                for item in self.items.values()
                if item.type == 6
                and not item.unreadable
                and item.props.get("note_id") == ident
                and (tag := item.props.get("tag_id", "")) in self.items
                and not self.items[tag].unreadable
            }
        )


def skip_reason(
    item: Item, deleted: bool, graph: Graph, excluded: list[str], e2ee: bool
) -> str | None:
    if item.unreadable or item.number("encryption_blob_encrypted"):
        return "locked" if item.number("is_locked") else "encrypted"
    if e2ee:
        return "target_encrypted"
    if deleted:
        return "deleted"
    if item.number("is_conflict") or item.props.get("conflict_original_id"):
        return "conflict"
    if item.number("deleted_time"):
        return "trash"
    if item.type == 1:
        path, reason = graph.folder(item.props.get("parent_id", ""))
        if reason:
            return reason
        if any(path == p or path.startswith(p + "/") for p in excluded):
            return "excluded_folder"
    if item.type not in {1, 4}:
        return "metadata" if item.type in {2, 5, 6} else "unsupported_type"
    return None


# Keys earlier versions of this gateway wrote; a rebuild removes them. OCR details,
# user data and encryption fields were nested inside "joplin", never top-level keys.
LEGACY_METADATA = frozenset(
    {
        "joplin",
        "joplin_body_range",
        "joplin_body_byte_range",
        "joplin_ocr",
        "ocr_text",
        "joplin_full_title",
        "joplin_source_url",
    }
)
# Keys this gateway owns: always rebuilt from the item, never carried over.
# "extraction" is shared: only records explicitly marked by="joplin" belong to us.
OWNED_METADATA = frozenset(
    {
        "managed_by",
        "joplin_id",
        "folder_path",
        "tags",
        "joplin_origin",
        "created_time",
        "updated_time",
        "user_created_time",
        "user_updated_time",
        "is_todo",
        "todo_due",
        "todo_completed",
        "markup_language",
        "source_url",
        "filename",
        "mime",
        "size",
        "joplin_resource_sha256",
        "joplin_ocr_resource_id",
    }
)


def source_metadata(
    item: Item, row: dict[str, Any], graph: Graph, previous: dict[str, Any] | None = None
) -> dict[str, Any]:
    # Rebuild this gateway's own keys from the item, including on reproject, and drop the
    # bulky copies earlier versions wrote. The catalogue retains the complete item; source
    # lists only need small display fields. Keys other features recorded on the row (how
    # the text was extracted, its encoding and language) are kept: when only tags or the
    # folder change, no new ingestion runs to put them back.
    folder, _ = graph.folder(item.props.get("parent_id", ""))
    metadata: dict[str, Any] = {
        key: value
        for key, value in (previous or {}).items()
        if key not in OWNED_METADATA
        and key not in LEGACY_METADATA
        and not (key == "extraction" and isinstance(value, dict) and value.get("by") == "joplin")
    }
    metadata |= {
        "managed_by": "joplin",
        "joplin_id": item.id,
        "folder_path": folder,
        "tags": graph.tags(item.id),
        "joplin_origin": row["origin"],
    }
    for name in ("created_time", "updated_time", "user_created_time", "user_updated_time"):
        if name in item.props:
            metadata[name] = item.props[name][:64]
    if item.type == 1 and row["origin"] != "ocr":
        for name in ("is_todo", "todo_due", "todo_completed", "markup_language"):
            metadata[name] = item.number(name)
        metadata["source_url"] = item.props.get("source_url", "")[:2048]
    if item.type == 4:
        filename = item.props.get("filename") or item.title
        extension = item.props.get("file_extension", "").lstrip(".")
        if (
            not item.props.get("filename")
            and extension
            and not filename.lower().endswith("." + extension.lower())
        ):
            filename += "." + extension
        metadata.update(
            filename=filename[:1000],
            mime=item.props.get("mime", "")[:255],
            size=item.number("size"),
            joplin_resource_sha256=row["resource_sha"],
        )
    return metadata


def ocr_extraction(item: Item) -> dict[str, Any]:
    return {"method": "ocr", "model": item.props.get("ocr_driver_id") or None, "by": "joplin"}


async def project(
    conn: Connection,
    row: dict[str, Any],
    graph: Graph,
    excluded: list[str],
    e2ee: bool,
) -> str:
    item = Item(**row["item_data"])
    if row["origin"] == "ocr" and item.id != row["item_id"]:
        # An upgraded catalogue row retains its old JSON until it is projected.
        item.id = row["item_id"]
        await store.update_ocr_item_data(conn, item)
    link = await store.link(conn, item.id)
    source_id = link["source_id"] if link else None
    if source_id and await publish_control.linked(conn, source_id):
        await store.mark_projected(conn, item.id, "publisher_owned")
        return "publisher_owned"
    reason = skip_reason(
        item, bool(row["deleted"]), graph, excluded, e2ee and row["origin"] == "sync"
    )
    if row["origin"] == "ocr":
        parent = graph.entries.get(item.props.get("ocr_resource_id", ""))
        if not parent:
            reason = "deleted"
        else:
            parent_item = Item(**parent["item_data"])
            reason = skip_reason(
                parent_item,
                bool(parent["deleted"]),
                graph,
                excluded,
                e2ee and parent.get("origin") == "sync",
            )
            if reason is None and not parent_item.props.get("ocr_text"):
                reason = "no_ocr"
    if item.type == 4:
        await project_ocr(conn, item, row, reason, graph, excluded)
    if reason:
        if reason in {"encrypted", "locked"}:
            await store.purge(conn, item.id, source_id)
        elif source_id:
            if reason == "no_ocr":
                await store.clear_ocr_extraction(conn, source_id)
            await store.withdraw(conn, source_id)
        await store.mark_projected(conn, item.id, reason)
        return reason
    current = await sources.get(conn, source_id, include_deleted=True) if source_id else None
    if (
        link
        and link["server_sha"] == row["item_sha"]
        and current is not None
        and current.deleted_at is None
    ):
        await store.mark_projected(conn, item.id, "server_authored")
        return "unchanged"
    metadata = source_metadata(item, row, graph, current.metadata if current else None)
    media = "text/html" if item.number("markup_language") == 2 else "text/markdown"
    if row["origin"] == "ocr":
        media = "text/plain"
        metadata["joplin_ocr_resource_id"] = item.props["ocr_resource_id"]
        metadata["extraction"] = ocr_extraction(graph.items[item.props["ocr_resource_id"]])
    if item.type == 1:
        raw = await blobs.put(conn, item.body.encode(), media)
        raw_sha = raw.sha256
    else:
        media = item.props.get("mime") or "application/octet-stream"
        if len(media.encode()) > 255:
            if current:
                await store.withdraw(conn, current.id)
            await store.mark_projected(conn, item.id, "unsupported_media_type")
            return "unsupported_media_type"
        document = document_type(item)
        ocr = item.props.get("ocr_text", "")
        if not document and not ocr:
            if current:
                await store.clear_ocr_extraction(conn, current.id)
                await store.withdraw(conn, current.id)
            await store.mark_projected(conn, item.id, "non_document")
            return "non_document"
        if not row["resource_sha"]:
            if current:
                await store.withdraw(conn, current.id)
            await store.mark_projected(conn, item.id, "missing_resource")
            return "missing_resource"
        raw_sha = row["resource_sha"]
        if not document and ocr:
            # An OCR transcript is a textual source, not an image passed to an extractor.
            # The original image remains in blobs exactly once and is linked in metadata.
            metadata["joplin_ocr_resource_id"] = item.id
            metadata["extraction"] = ocr_extraction(item)
            media = "text/plain"
            raw_sha = (await blobs.put(conn, ocr.encode(), media)).sha256
    title = item.title
    # A structurally valid future item with overlong display fields still syncs unchanged.
    if len(title.encode()) > 4000 or len(title) > 1000:
        title = title.encode()[:4000].decode(errors="ignore")[:1000]
    origin = item.props.get("source_url") or f"joplin:{item.id}"
    if len(origin.encode()) > 4000:
        origin = f"joplin:{item.id}"
    content_key = hashlib.sha256((item.title + "\0" + raw_sha + "\0" + media).encode()).hexdigest()
    provenance = link["provenance"] if link else "original"
    try:
        hints = json.loads(item.props.get("user_data") or "{}")
        if hints.get("org.google-lm", {}).get("provenance", {}).get("v") == "derived":
            provenance = "derived"
    except (ValueError, AttributeError):
        pass
    if current:
        if provenance == "derived" and current.provenance != "derived":
            await ingestion.mark_derived(conn, current.id)
        if current.deleted_at is not None:
            await store.cancel_ingestions(conn, current.id)
        await store.restore(conn, current.id)
        await sources.update(
            conn,
            current.id,
            SourcePatch(title=title, origin_uri=origin, media_type=media, metadata=metadata),
        )
        source = current
    else:
        source = await sources.create(
            conn,
            SourceCreate(
                kind="note" if item.type == 1 and row["origin"] != "ocr" else "file",
                provenance=provenance,
                title=title,
                origin_uri=origin,
                media_type=media,
                metadata=metadata,
                created_by=row["actor"] or "joplin:import",
            ),
        )
    changed = (
        not link
        or link["content_key"] != content_key
        or not current
        or current.deleted_at is not None
    )
    if changed:
        await sources.set_status(conn, source.id, "pending")
        await jobs.enqueue(
            conn,
            "source.ingest",
            {
                "source_id": source.id,
                "raw_sha256": raw_sha,
                "media_type": media,
                "reason": "update" if current else "create",
            },
            dedupe_key=f"source.ingest:{source.id}:{raw_sha}",
            created_by=row["actor"],
        )
    await store.save_link(
        conn,
        item.id,
        source_id=source.id,
        provenance=provenance,
        ingest_sha=raw_sha,
        content_key=content_key,
        client_owned=1 if link and link["server_sha"] else 0,
    )
    await store.mark_projected(conn, item.id, None)
    return "imported" if changed else "unchanged"


async def batch(conn: Connection, limit: int = 20) -> dict[str, int]:
    # Serialize with uploads, imports and write-back so a stale job cannot resurrect old content.
    await store.state(conn, lock=True)
    pending = await store.pending_details(conn, limit)
    if not pending:
        return {}
    graph = Graph(await store.catalog(conn, graph_only=True))
    nb = await notebook.get(conn)
    excluded = nb.settings.get("joplin_excluded_folders", []) if nb else []
    e2ee = await store.encrypted_target(conn)
    result: dict[str, int] = {}
    updates: list[dict[str, Any]] = []
    for row in pending:
        item = Item(**row["item_data"])
        media = "text/html" if item.number("markup_language") == 2 else "text/markdown"
        raw_sha = hashlib.sha256(item.body.encode()).hexdigest()
        content_key = hashlib.sha256(
            (item.title + "\0" + raw_sha + "\0" + media).encode()
        ).hexdigest()
        reason = skip_reason(
            item, bool(row["deleted"]), graph, excluded, e2ee and row["origin"] == "sync"
        )
        origin = item.props.get("source_url") or f"joplin:{item.id}"
        if (
            item.type == 1
            and row["origin"] != "ocr"
            and reason is None
            and row["source_id"]
            and row["source_deleted"] is None
            and row["content_key"] == content_key
            and len(origin.encode()) <= 4000
            and row["source_metadata"].get("managed_by") == "joplin"
            and "org.google-lm" not in item.props.get("user_data", "")
        ):
            updates.append(
                {
                    "id": row["source_id"],
                    "item_id": item.id,
                    "origin_uri": origin,
                    "metadata": source_metadata(item, row, graph, row["source_metadata"]),
                }
            )
            outcome = "unchanged"
        else:
            outcome = await project(conn, row, graph, excluded, e2ee)
        result[outcome] = result.get(outcome, 0) + 1
    await store.metadata_batch(conn, updates)
    return result
