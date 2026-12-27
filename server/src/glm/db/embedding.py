"""Database embedding SQL, shared with hybrid retrieval through a validated fragment."""

import json

import oracledb

from glm.db.settings import OnnxSettings
from glm.db.sql import Connection, identifier
from glm.dto import Vector
from glm.ops.database import call_limit


def query_fragment(model: str, bind_name: str = "query_text") -> str:
    return f"VECTOR_EMBEDDING({identifier(model)} USING :{identifier(bind_name)} AS data)"


async def embed_batch(conn: Connection, model: str, texts: list[str]) -> list[Vector]:
    if not texts:
        return []
    # Execution and fetches both perform inference; restore the caller's ordinary limit.
    with call_limit(conn, OnnxSettings().embed_call_seconds):
        return await _embed_batch(conn, model, texts)


async def _embed_batch(conn: Connection, model: str, texts: list[str]) -> list[Vector]:
    if any(len(text.encode()) > 4000 for text in texts):
        result: list[Vector] = []
        with conn.cursor() as cursor:
            for text in texts:
                await cursor.execute(
                    f"select vector_embedding({identifier(model)} using :text as data) from dual",
                    {"text": text},
                )
                row = await cursor.fetchone()
                result.append(list(row[0]))
        return result
    with conn.cursor() as cursor:
        cursor.setinputsizes(texts=oracledb.DB_TYPE_CLOB)
        await cursor.execute(
            f"""select vector_embedding({identifier(model)} using j.text as data)
            from json_table(:texts, '$[*]' columns (
                ordinal for ordinality, text clob path '$' error on error)) j order by j.ordinal""",
            {"texts": json.dumps(texts, ensure_ascii=False)},
        )
        return [list(row[0]) for row in await cursor.fetchall()]
