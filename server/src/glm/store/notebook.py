"""Singleton notebook metadata. Updates serialize settings merges with a row lock."""

from glm.db.sql import Connection, execute, one
from glm.dto import Notebook, NotebookPatch, new_id


async def get(conn: Connection) -> Notebook | None:
    row = await one(conn, "select * from notebook")
    return Notebook.model_validate(row) if row else None


async def create(conn: Connection, title: str) -> Notebook:
    existing = await get(conn)
    if existing:
        return existing
    await execute(
        conn, "insert into notebook(id,title) values(:id,:title)", {"id": new_id(), "title": title}
    )
    result = await get(conn)
    assert result is not None
    return result


async def update(conn: Connection, patch: NotebookPatch) -> Notebook:
    row = await one(conn, "select * from notebook for update")
    if not row:
        raise KeyError("notebook")
    fields = patch.model_dump(exclude_unset=True)
    if fields.get("title", "present") is None:
        raise ValueError("title cannot be null")
    if "settings" in fields:
        if fields["settings"] is None:
            raise ValueError("settings cannot be null")
        fields["settings"] = {**row["settings"], **fields["settings"]}
    if fields:
        await execute(
            conn,
            "update notebook set "
            + ",".join(f"{k}=:{k}" for k in fields)
            + ",updated_at=systimestamp",
            fields,
        )
    result = await get(conn)
    assert result is not None
    return result
