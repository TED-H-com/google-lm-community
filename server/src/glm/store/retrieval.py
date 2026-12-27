"""Current-source hybrid retrieval, one statement for embedding, ranking, fusion and expansion."""

import array
import json
from typing import Any

from glm.db.sql import Connection, identifier, rows
from glm.dto import EmbeddingSet
from glm.retrieve.text import identifier_only
from glm.retrieve.types import Chunk, Hit, SearchRequest, SourceRef

COLUMNS = """c.id,c.source_id,c.version,c.ordinal,c.is_current,c.text_content as text,
 c.heading_path,c.page_from,c.page_to,c.char_start,c.char_end,c.token_estimate,c.anchor,
 s.title,s.kind,s.provenance,
 case when s.provenance='derived' and s.approved_version=s.current_version
   and s.approved_version=c.version then 1 else 0 end as approved,
 s.origin_uri,s.media_type,s.metadata,sv.content_sha256"""


def filters(request: SearchRequest, binds: dict[str, Any]) -> str:
    where = "c.is_current=1 and " + source_filters(request, binds)
    return where


def source_filters(request: SearchRequest, binds: dict[str, Any]) -> str:
    where = "s.enabled=1 and s.deleted_at is null"
    if not request.include_derived:
        if request.include_curated:
            where += (
                " and (s.provenance='original'"
                " or (s.provenance='derived' and s.approved_version=s.current_version))"
            )
        else:
            where += " and s.provenance='original'"
    for field, column in (("source_ids", "s.id"), ("kinds", "s.kind")):
        values = getattr(request, field)
        if values is not None:
            binds[field] = json.dumps(values)
            where += (
                f" and {column} in (select value from json_table(:{field}, '$[*]' "
                "columns(value varchar2(100) path '$')))"
            )
    return where


def hit(row: dict[str, Any]) -> Hit:
    anchor = row.get("anchor")
    if isinstance(anchor, str):
        try:
            anchor = json.loads(anchor)
        except ValueError:
            anchor = None
    table_header = row.get("table_header")
    if table_header is None and isinstance(anchor, dict):
        raw_header = anchor.get("table_header")
        if isinstance(raw_header, dict):
            table_header = raw_header
    raw_metadata = row.get("metadata")
    if isinstance(raw_metadata, str):
        try:
            raw_metadata = json.loads(raw_metadata)
        except ValueError:
            raw_metadata = {}
    elif not isinstance(raw_metadata, dict):
        raw_metadata = {}
    value = Hit(
        chunk=Chunk.model_validate({**row, "table_header": table_header}),
        source=SourceRef(
            id=row["source_id"],
            approved=bool(row.get("approved")),
            metadata=raw_metadata,
            **{
                k: row[k]
                for k in (
                    "title",
                    "kind",
                    "provenance",
                    "origin_uri",
                    "media_type",
                )
                if k in row and row[k] is not None
            },
        ),
        score=float(row.get("fused_score", 0)),
        vector_rank=row.get("vector_rank"),
        text_rank=row.get("text_rank"),
        passage_text=row["text"],
    )

    value._version_sha256 = row.get("content_sha256", "")
    return value


async def search(
    conn: Connection,
    request: SearchRequest,
    embedding_set: EmbeddingSet,
    text_query: str | None,
    query_sql: tuple[str, dict[str, str]] | None = None,
    query_vector: list[float] | None = None,
) -> list[Hit]:
    binds: dict[str, Any] = {"top_k": request.k, "candidates": max(50, request.k * 4)}
    where = filters(request, binds)
    branches: list[str] = []
    if request.mode != "text":
        if query_sql:
            expression, query_binds = query_sql
            binds.update(query_binds)
        else:
            expression = ":query_vector"
            binds["query_vector"] = array.array("f", query_vector or [])
        branches.append(f"q as (select /*+ materialize */ {expression} embedding from dual)")
        branches.append(f"""v as (
          select c.id, row_number() over(
          order by vector_distance(v.embedding,q.embedding,cosine),
          coalesce(s.title,''),coalesce(s.origin_uri,''),c.ordinal,c.char_start,
          sv.content_sha256,c.id) r
          from chunks c join sources s on s.id=c.source_id
          join source_versions sv on sv.source_id=c.source_id and sv.version=c.version
          join {identifier(embedding_set.table_name)} v on v.chunk_id=c.id cross join q
          where {where} order by r fetch first :candidates rows only)""")
    else:
        branches.append("v as (select id, 0 r from chunks where 1=0)")
    if request.mode != "vector" and text_query:
        binds["text_query"] = text_query
        branches.append(f"""t as (
          select c.id,row_number() over(
          order by score(1) desc,
          coalesce(s.title,''),coalesce(s.origin_uri,''),c.ordinal,c.char_start,
          sv.content_sha256,c.id) r
          from chunks c join sources s on s.id=c.source_id
          join source_versions sv on sv.source_id=c.source_id and sv.version=c.version
          where {where} and contains(c.text_content,:text_query,1)>0
          order by r fetch first :candidates rows only)""")
    else:
        branches.append("t as (select id, 0 r from chunks where 1=0)")
    fused_expr = (
        "case when t.r is not null then 1/(60+t.r)+coalesce(0.0001/(60+v.r),0)"
        " else coalesce(0.001/(60+v.r),0) end"
        if text_query and request.mode != "vector" and identifier_only(request.query)
        else "coalesce(1/(60+v.r),0)+coalesce(1/(60+t.r),0)"
    )
    branches.append(f"""f as (select coalesce(v.id,t.id) id,v.r vector_rank,t.r text_rank,
       {fused_expr} fused_score
       from v full outer join t on t.id=v.id),
       ranked as (select f.* from f join chunks c on c.id=f.id join sources s on s.id=c.source_id
          join source_versions sv on sv.source_id=c.source_id and sv.version=c.version
       order by f.fused_score desc,
       coalesce(s.title,''),coalesce(s.origin_uri,''),c.ordinal,c.char_start,sv.content_sha256,c.id
       fetch first :top_k rows only)""")
    expansion = ""
    extra = ""
    if request.expand_neighbors:
        binds["neighbors"] = request.expand_neighbors
        expansion = """join chunks n on n.source_id=c.source_id and n.version=c.version
          and n.ordinal between c.ordinal-:neighbors and c.ordinal+:neighbors"""
        extra = ",n.ordinal neighbor_ordinal,n.text_content neighbor_text"
    result = await rows(
        conn,
        "with "
        + ",".join(branches)
        + f"""
      select {COLUMNS},f.vector_rank,f.text_rank,f.fused_score {extra}
      from ranked f join chunks c on c.id=f.id join sources s on s.id=c.source_id
          join source_versions sv on sv.source_id=c.source_id and sv.version=c.version
      {expansion} order by f.fused_score desc,
      coalesce(s.title,''),coalesce(s.origin_uri,''),c.ordinal,c.char_start,sv.content_sha256,c.id""",
        binds,
    )
    hits: dict[str, Hit] = {}
    neighbors: dict[str, dict[int, str]] = {}
    for row in result:
        chunk_id = row["id"]
        if chunk_id not in hits:
            hits[chunk_id] = hit(row)
        if request.expand_neighbors:
            neighbors.setdefault(chunk_id, {})[row["neighbor_ordinal"]] = row["neighbor_text"]
    for chunk_id, parts in neighbors.items():
        # Context separators are synthetic; the citation target remains the untouched hit.
        hits[chunk_id].passage_text = "\n".join(parts[n] for n in sorted(parts))
    return list(hits.values())


async def context_size(conn: Connection, request: SearchRequest) -> int:
    binds: dict[str, Any] = {}
    where = filters(request, binds)
    result = await rows(
        conn,
        f"""select coalesce(sum(coalesce(c.token_estimate,
       c.char_end-c.char_start)),0) tokens from chunks c join sources s on s.id=c.source_id
       where {where}""",
        binds,
    )
    return int(result[0]["tokens"])


async def full_context(conn: Connection, request: SearchRequest) -> list[Hit]:
    binds: dict[str, Any] = {}
    where = filters(request, binds)
    return [
        hit(row)
        for row in await rows(
            conn,
            f"""select {COLUMNS} from chunks c
       join sources s on s.id=c.source_id
       join source_versions sv on sv.source_id=c.source_id and sv.version=c.version
       where {where}
       order by case s.provenance when 'original' then 0 else 1 end,s.id,c.ordinal""",
            binds,
        )
    ]


async def source_languages(
    conn: Connection, request: SearchRequest, *, bilingual_preview: bool = False
) -> dict[str, int]:
    """One vote per usable source; mixed-prose documents do not vote monolingual."""
    binds: dict[str, Any] = {}
    where = source_filters(request, binds)
    if bilingual_preview:
        sql = f"""select count(*) total,
      coalesce(sum(case when mixed = 0 and ratio between 0.5 and 1 then 1 else 0 end),0) chinese,
      coalesce(sum(case when mixed = 0 and ratio between 0 and 0.1 then 1 else 0 end),0) non_chinese
      from (select json_value(s.metadata,'$.han_ratio' returning number null on error) ratio,
                   case when coalesce(json_value(s.metadata,'$.planning_mixed_prose_v3'),
                                      json_value(s.metadata,'$.planning_mixed_prose_v2'),
                                      json_value(s.metadata,'$.planning_mixed_prose_v1')) = 'true'
                        then 1 else 0 end mixed
            from sources s where {where} and s.current_version is not null)"""
    else:
        sql = f"""select count(*) total,
      coalesce(sum(case when ratio between 0.5 and 1 then 1 else 0 end),0) chinese,
      coalesce(sum(case when ratio between 0 and 0.1 then 1 else 0 end),0) non_chinese
      from (select json_value(s.metadata,'$.han_ratio' returning number null on error) ratio
            from sources s where {where} and s.current_version is not null)"""
    result = await rows(conn, sql, binds)
    return {key: int(value) for key, value in result[0].items()}
