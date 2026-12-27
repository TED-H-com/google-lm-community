"""Publish only notebook-authored notes, yielding permanently to a client edit."""

import hashlib
import io
import json
import time
from uuid import uuid4

from glm.db.sql import Connection
from glm.joplin.format import iso, millis, parse, serialize
from glm.store import joplin as store
from glm.store import sources


def timestamp(previous: int = 0) -> int:
    now = int(time.time() * 1000)
    result = max(previous + 1, now - 60000)
    if result > now:
        raise store.TargetUnavailable(
            "Previous note timestamp is in the future; retry after clock catches up"
        )
    return result


async def folder(conn: Connection, *, derived: bool = False) -> str:
    clock = await store.state(conn, lock=True)
    key = "derived_folder_id" if derived else "folder_id"
    ident = clock[key]
    if ident:
        raw = await store.get_bytes(conn, f"{ident}.md")
        if raw:
            item = parse(raw)
            if not item.number("deleted_time") and not item.unreadable:
                return ident
    parent = await folder(conn) if derived else ""
    ident, stamp = uuid4().hex, iso(timestamp())
    raw = serialize(
        ident,
        2,
        "Derived · 衍生筆記" if derived else "google-lm",
        parent_id=parent,
        created_time=stamp,
        updated_time=stamp,
        user_created_time=stamp,
        user_updated_time=stamp,
    )
    await store.put(conn, f"{ident}.md", io.BytesIO(raw), "joplin:server", internal=True)
    await store.set_folder(conn, ident, derived=derived)
    return ident


async def publish(conn: Connection, source_id: str) -> bool:
    clock = await store.state(conn, lock=True)
    if not clock["enabled"] or await store.encrypted_target(conn):
        return False
    source = await sources.get(conn, source_id, include_deleted=True)
    if (
        not source
        or source.publisher_document_id is not None
        or source.kind != "note"
        or source.metadata.get("managed_by") == "joplin"
        or (source.created_by or "").startswith("joplin:")
    ):
        return False
    link = await store.source_link(conn, source_id)
    if link and link["client_owned"]:
        return False
    ident = link["item_id"] if link else uuid4().hex
    old = await store.get_bytes(conn, f"{ident}.md")
    if link and (not old or hashlib.sha256(old).hexdigest() != link["server_sha"]):
        await store.save_link(conn, ident, client_owned=1)
        return False
    previous = parse(old) if old else None
    ms = timestamp(millis(previous.props.get("updated_time", "")) if previous else 0)
    stamp = iso(ms)
    parent = await folder(conn, derived=source.provenance == "derived")
    body = await store.source_text(conn, source_id)
    raw = serialize(
        ident,
        1,
        source.title or "",
        body,
        parent_id=parent,
        source="google-lm",
        source_application="org.google-lm",
        updated_time=stamp,
        created_time=previous.props["created_time"] if previous else stamp,
        user_created_time=previous.props["created_time"] if previous else stamp,
        user_updated_time=stamp,
        deleted_time=ms if source.deleted_at else 0,
        user_data=json.dumps({"org.google-lm": {"provenance": {"v": source.provenance, "t": ms}}}),
    )
    written = await store.put(
        conn,
        f"{ident}.md",
        io.BytesIO(raw),
        "joplin:server",
        internal=True,
        expected_sha=link["server_sha"] if link else None,
    )
    await store.save_link(
        conn,
        ident,
        source_id=source.id,
        provenance=source.provenance,
        server_sha=written["sha256"],
        published_version=source.current_version,
        published_deleted=int(source.deleted_at is not None),
        client_owned=0,
    )
    return True
