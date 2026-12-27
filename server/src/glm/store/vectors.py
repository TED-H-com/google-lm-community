"""Exact-search and embedding-set lifecycle. Lifecycle DDL requires a dedicated connection.

Creating/dropping a set commits implicitly; writing vectors and switching active do not.
The first set is active automatically. Never drop an active set. Re-embedding callers
must fill and validate their new set before switching it, in one short transaction.
"""

import array
import math
from collections.abc import Sequence

import oracledb

from glm.db.sql import Connection, error_code, execute, executemany, identifier, one, rows
from glm.dto import EmbeddingSet, JsonObject, SearchHit, SourceFilters, Vector, new_id
from glm.store.chunks import Chunk

TERMINAL_REEMBED_TARGETS = """from embedding_sets e join jobs j
    on j.id=json_value(e.params,'$.reembed_job')
    where e.is_active=0 and j.kind='notebook.reembed'
    and j.state in ('failed','cancelled','succeeded')
    and not exists (
        select 1 from embedding_sets successor join jobs successor_job
        on successor_job.id=json_value(successor.params,'$.reembed_job')
        where json_value(successor.params,'$.previous_set')=e.id
        and successor_job.kind='notebook.reembed'
        and successor_job.state in ('queued','running')
    )"""


async def list_sets(conn: Connection) -> list[EmbeddingSet]:
    return [
        EmbeddingSet.model_validate(r)
        for r in await rows(conn, "select * from embedding_sets order by id")
    ]


async def get_set(conn: Connection, set_id: str) -> EmbeddingSet:
    row = await one(conn, "select * from embedding_sets where id=:id", {"id": set_id})
    if row is None:
        raise KeyError(set_id)
    return EmbeddingSet.model_validate(row)


async def active(conn: Connection) -> EmbeddingSet:
    row = await one(conn, "select * from embedding_sets where is_active=1")
    if row is None:
        raise LookupError("No active embedding set; initialize the notebook")
    return EmbeddingSet.model_validate(row)


async def create_set(
    conn: Connection,
    provider: str,
    model: str,
    dims: int,
    params: JsonObject | None = None,
    *,
    initialization_seed: bool = False,
) -> EmbeddingSet:
    if not 1 <= dims <= 65535:
        raise ValueError("dims must be between 1 and 65535")
    set_id = new_id()
    table = identifier(f"chunk_vec_{set_id}")
    await execute(
        conn,
        f"""create table {table} (chunk_id varchar2(26) primary key
        references chunks(id) on delete cascade, embedding vector({dims}, float32) not null)""",
    )
    try:
        # Serialize with active switches and other set creation using the singleton row.
        await one(conn, "select id from notebook for update")
        sets = await list_sets(conn)
        await execute(
            conn,
            """insert into embedding_sets
            (id,provider,model,dims,params,table_name,is_active) values(:id,:p,:m,:d,:a,:t,:on_)""",
            {
                "id": set_id,
                "p": provider,
                "m": model,
                "d": dims,
                "a": params or {},
                "t": table,
                "on_": int(not sets),
            },
        )
        if initialization_seed:
            from glm.store.archive import remember_seed

            await remember_seed(conn, "EMBEDDING_SETS", "ID", set_id)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        await execute(conn, f"drop table {table} purge")
        raise
    return await get_set(conn, set_id)


async def switch_active(conn: Connection, set_id: str) -> None:
    await one(conn, "select id from notebook for update")
    item = await get_set(conn, set_id)
    if item.lifecycle != "ready":
        raise ValueError("Cannot activate an embedding set being dropped")
    await execute(conn, "update embedding_sets set is_active=0 where is_active=1")
    await execute(conn, "update embedding_sets set is_active=1 where id=:id", {"id": set_id})


async def drop_set(conn: Connection, set_id: str) -> None:
    """Mark inactive metadata before DDL so concurrent activation cannot race a drop.

    If DROP fails, the 'dropping' row remains and the same call safely resumes it.
    """
    await one(conn, "select id from notebook for update")
    item = await get_set(conn, set_id)
    if item.is_active:
        raise ValueError("Cannot drop the active embedding set")
    await execute(
        conn, "update embedding_sets set lifecycle='dropping' where id=:id", {"id": set_id}
    )
    await conn.commit()
    table = identifier(item.table_name)
    try:
        await execute(conn, f"drop table {table} purge")
    except Exception as exc:
        if error_code(exc) != 942:
            raise
    await execute(conn, "delete from embedding_sets where id=:id", {"id": set_id})
    await conn.commit()


async def terminal_reembed_targets(conn: Connection, limit: int = 20) -> list[str]:
    found = await rows(
        conn,
        f"select e.id {TERMINAL_REEMBED_TARGETS} order by e.id fetch first :n rows only",
        {"n": limit},
    )
    return [row["id"] for row in found]


async def drop_terminal_reembed_target(conn: Connection, set_id: str) -> bool:
    """Recheck under the activation lock before starting resumable drop DDL."""
    await one(conn, "select id from notebook for update")
    eligible = await one(
        conn,
        f"select e.id {TERMINAL_REEMBED_TARGETS} and e.id=:id",
        {"id": set_id},
    )
    if not eligible:
        await conn.rollback()
        return False
    try:
        await drop_set(conn, set_id)
    except KeyError:
        await conn.rollback()
        return False
    return True


def as_vector(values: Sequence[float], dims: int) -> array.array[float]:
    if len(values) != dims or not all(math.isfinite(x) for x in values):
        raise ValueError(f"Expected {dims} finite vector components")
    return array.array("f", values)


async def write(
    conn: Connection, set_id: str, chunk_ids: Sequence[str], embeddings: Sequence[Vector]
) -> None:
    item = await get_set(conn, set_id)
    if item.lifecycle != "ready":
        raise ValueError("Cannot write an embedding set being dropped")
    if len(chunk_ids) != len(embeddings):
        raise ValueError("One vector is required per chunk")
    table = identifier(item.table_name)
    values = [
        {"id": chunk_id, "v": as_vector(vector, item.dims)}
        for chunk_id, vector in zip(chunk_ids, embeddings, strict=True)
    ]
    await executemany(
        conn,
        f"""merge into {table} t using (select :id id from dual) s
        on (t.chunk_id=s.id) when matched then update set t.embedding=:v
        when not matched then insert(chunk_id,embedding) values(:id,:v)""",
        values,
        {"v": oracledb.DB_TYPE_VECTOR},
    )


async def nearest(
    conn: Connection, query_vector: Vector, k: int = 10, filters: SourceFilters | None = None
) -> list[SearchHit]:
    """Current, enabled, nondeleted evidence. Use provenance='original' for independent evidence."""
    if not 1 <= k <= 200:
        raise ValueError("k must be between 1 and 200")
    item = await active(conn)
    binds = {"q": as_vector(query_vector, item.dims), "k": k}
    predicates = []
    for key, value in (filters or SourceFilters()).model_dump(exclude_none=True).items():
        predicates.append(f"s.{key}=:{key}")
        binds[key] = int(value) if isinstance(value, bool) else value
    sql = f"""select c.*,s.title as source_title,s.kind as source_kind,s.provenance,
        case when s.provenance='derived' and s.approved_version=s.current_version
          and s.approved_version=c.version then 1 else 0 end as approved,
        vector_distance(v.embedding,:q,COSINE) as distance
        from {identifier(item.table_name)} v join chunks c on c.id=v.chunk_id
        join sources s on s.id=c.source_id
        where c.is_current=1 and s.enabled=1 and s.deleted_at is null"""
    if predicates:
        sql += " and " + " and ".join(predicates)
    sql += " order by distance,c.id fetch first :k rows only"
    return [
        SearchHit(chunk=Chunk.model_validate(r), distance=r["distance"])
        for r in await rows(conn, sql, binds)
    ]
