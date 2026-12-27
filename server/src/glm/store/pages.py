"""Page-specific SQL; writes join the caller's short transaction."""

import json
from typing import Any

from glm.answer.types import Message
from glm.db.sql import Connection, execute, pagination, rows
from glm.dto import new_id


async def hydrate_aliases(conn: Connection, m: Message) -> None:
    if not m.page or not m.page.get("aliases"):
        return
    aliases = m.page["aliases"]
    targets = list(
        {
            (str(a["source_id"]), int(a["version"]))
            for a in aliases.values()
            if a.get("source_id") is not None and a.get("version") is not None
        }
    )
    texts: dict[tuple[str, int], str] = {}
    source_meta: dict[str, dict[str, Any]] = {}
    if targets:
        found = await rows(
            conn,
            """select v.source_id, v.version, v.text_content, s.title, s.origin_uri, s.metadata
            from json_table(:targets, '$[*]' columns(
                source_id varchar2(26) path '$.source_id',
                version number(10) path '$.version'
            )) t
            join sources s on s.id = t.source_id and s.deleted_at is null
            join source_versions v on v.source_id = t.source_id and v.version = t.version""",
            {"targets": json.dumps([{"source_id": sid, "version": ver} for sid, ver in targets])},
        )
        texts = {(r["source_id"], int(r["version"])): (r["text_content"] or "") for r in found}
        source_meta = {
            r["source_id"]: {
                "title": r["title"],
                "origin_uri": r["origin_uri"],
                "metadata": r["metadata"],
            }
            for r in found
        }
    snapshots = {c.marker: c for c in m.citations}
    for alias in aliases.values():
        sid = str(alias.get("source_id"))
        key = (sid, int(alias.get("version", 0)))
        snapshot = snapshots.get(alias.get("marker"))
        if sid in source_meta:
            meta = source_meta[sid]
            if not alias.get("source_title") and meta["title"]:
                alias["source_title"] = meta["title"]
            if not alias.get("origin_uri") and meta["origin_uri"]:
                alias["origin_uri"] = meta["origin_uri"]
            if not alias.get("metadata") and meta["metadata"]:
                alias["metadata"] = meta["metadata"]
        if key in texts:
            start = int(alias.get("char_start", 0))
            end = int(alias.get("char_end", 0))
            alias["quote"] = texts[key][start:end]
            alias["available"] = True
        else:
            alias["available"] = snapshot.available if snapshot is not None else False
            if not alias.get("quote") and snapshot is not None:
                alias["quote"] = snapshot.quote


async def list_pages(conn: Connection, limit: int = 50, cursor: str | None = None):
    return await rows(
        conn,
        """select id,thread_id,content,created_at from messages
        where json_value(metadata,'$.format')='page' and status='completed'
        and (:page_cursor is null or id<:page_cursor)
        order by id desc fetch first :page_limit rows only""",
        pagination(limit, cursor),
    )


async def feedback(
    conn: Connection, message_id: str, key: str, kind: str, note: str | None, actor: str
) -> str:
    value = new_id()
    await execute(
        conn,
        """insert into page_feedback(id,message_id,block_key,kind,note,actor)
        values(:id,:message,:key,:kind,:note,:actor)""",
        {
            "id": value,
            "message": message_id,
            "key": key,
            "kind": kind,
            "note": note,
            "actor": actor,
        },
    )
    return value


async def save_page_trace(
    conn: Connection,
    message_id: str,
    format_requested: str,
    corrections: list[dict[str, Any]],
) -> None:
    await execute(
        conn,
        """update retrieval_traces
        set trace=json_mergepatch(json_serialize(trace returning clob),:patch returning json)
        where message_id=:id""",
        {
            "id": message_id,
            "patch": {
                "format_requested": format_requested,
                "page_corrections": corrections,
            },
        },
    )
