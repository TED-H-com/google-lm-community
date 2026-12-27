"""Durable page conversion checkpoints; only digests, never credentials, form cache keys."""

from glm.db.sql import Connection, execute, rows


async def completed(conn: Connection, source_id: str, cache_key: str) -> dict[int, str]:
    return {
        int(r["page_number"]): r["text_content"] or ""
        for r in await rows(
            conn,
            "select page_number,text_content from source_ocr_pages "
            "where source_id=:s and cache_key=:k",
            {"s": source_id, "k": cache_key},
        )
    }


async def save(conn: Connection, source_id: str, cache_key: str, page: int, text: str) -> None:
    await execute(
        conn,
        """merge into source_ocr_pages t using
        (select :s source_id,:k cache_key,:p page_number from dual) v
        on(t.source_id=v.source_id and t.cache_key=v.cache_key and t.page_number=v.page_number)
        when not matched then insert(source_id,cache_key,page_number,text_content)
        values(:s,:k,:p,:text)""",
        {"s": source_id, "k": cache_key, "p": page, "text": text},
    )


async def clear(conn: Connection, source_id: str) -> None:
    await execute(conn, "delete from source_ocr_pages where source_id=:s", {"s": source_id})
