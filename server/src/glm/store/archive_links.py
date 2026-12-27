"""Origin records and batched target checks for imported note link projections."""

from datetime import UTC, datetime
from typing import Any

from glm.db.sql import Connection, execute, one, rows

KEY = "archive_link_origins"


async def origins(conn: Connection) -> list[dict[str, Any]]:
    book = await one(conn, "select id,settings from notebook")
    if not book:
        return []
    values = book["settings"].get(KEY, [])
    return (
        [v for v in values if isinstance(v, dict) and v.get("id") == book["id"]]
        if isinstance(values, list)
        else []
    )


async def record(conn: Connection, notebook: dict[str, Any]) -> None:
    book = await one(conn, "select id,settings from notebook for update")
    slug = notebook.get("slug")
    if not book or book["id"] != notebook.get("id") or not isinstance(slug, str) or not slug:
        return
    settings = dict(book["settings"])
    previous = settings.get(KEY, [])
    previous = previous if isinstance(previous, list) else []
    entry = {
        "id": book["id"],
        "slug": slug,
        "public_url": notebook.get("public_url", ""),
        "imported_at": datetime.now(UTC).isoformat(),
    }
    settings[KEY] = [
        v
        for v in previous
        if isinstance(v, dict)
        and (v.get("slug"), v.get("public_url")) != (slug, entry["public_url"])
    ] + [entry]
    await execute(conn, "update notebook set settings=:settings", {"settings": settings})


async def available(conn: Connection, ids: set[str]) -> set[tuple[str, str, int]]:
    result = set()
    ordered = sorted(ids)
    for offset in range(0, len(ordered), 500):
        binds = {f"v{i}": v for i, v in enumerate(ordered[offset : offset + 500])}
        names = ",".join(":" + key for key in binds)
        for row in await rows(
            conn,
            f"select 'passage' kind,source_id id,version v from source_versions "
            f"where source_id in ({names}) union all "
            f"select 'attachment' kind,id,0 v from note_attachments where id in ({names})",
            binds,
        ):
            result.add((row["kind"], row["id"], int(row["v"])))
    return result
