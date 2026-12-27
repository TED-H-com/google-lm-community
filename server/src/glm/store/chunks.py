"""Citation primitives. Historical chunks remain resolvable after a version switch."""

from glm.db.sql import Connection, one, rows
from glm.dto import Chunk

SELECT = """select c.*,s.title as source_title,s.kind as source_kind,s.provenance,
 case when s.provenance='derived' and s.approved_version=s.current_version
   and s.approved_version=c.version then 1 else 0 end as approved
 from chunks c join sources s on s.id=c.source_id"""


async def get(conn: Connection, chunk_id: str) -> Chunk | None:
    row = await one(conn, SELECT + " where c.id=:id", {"id": chunk_id})
    return Chunk.model_validate(row) if row else None


async def list_version(conn: Connection, source_id: str, version: int) -> list[Chunk]:
    return [
        Chunk.model_validate(r)
        for r in await rows(
            conn,
            SELECT + " where c.source_id=:s and c.version=:v order by c.ordinal",
            {"s": source_id, "v": version},
        )
    ]


async def neighbours(conn: Connection, chunk_id: str, n: int = 1) -> list[Chunk]:
    if n < 0:
        raise ValueError("n must be nonnegative")
    chunk = await get(conn, chunk_id)
    if chunk is None:
        raise KeyError(chunk_id)
    return [
        Chunk.model_validate(r)
        for r in await rows(
            conn,
            SELECT
            + """
        where c.source_id=:s and c.version=:v and c.ordinal between :lo and :hi
        order by c.ordinal""",
            {
                "s": chunk.source_id,
                "v": chunk.version,
                "lo": chunk.ordinal - n,
                "hi": chunk.ordinal + n,
            },
        )
    ]


async def read_range(conn: Connection, source_id: str, version: int, start: int, end: int) -> str:
    """Read [start,end) in Unicode code points, including astral characters (not UTF-16 units)."""
    row = await one(
        conn,
        "select text_content from source_versions where source_id=:s and version=:v",
        {"s": source_id, "v": version},
    )
    if row is None:
        raise KeyError((source_id, version))
    text = row["text_content"] or ""
    if not 0 <= start <= end <= len(text):
        raise ValueError("Character range is outside the source version")
    return text[start:end]
