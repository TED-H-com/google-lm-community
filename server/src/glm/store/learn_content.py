"""Evidence-only sampling, gap clustering, derived navigation and quality history."""

import hashlib
import math
from typing import Any

import oracledb

from glm.db.sql import Connection, execute, executemany, identifier, one, rows
from glm.dto import EmbeddingSet, new_id, now, utc
from glm.embed import estimate_tokens
from glm.jobs.errors import record_failure
from glm.learn.settings import Policy
from glm.store import ingestion, learn, vectors

EVIDENCE = "s.provenance='original' and s.enabled=1 and s.deleted_at is null and s.status='ready'"


class EmbeddingSetChanged(Exception):
    pass


async def missing_gap_embeddings(conn: Connection, set_id: str, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select g.id,g.question from knowledge_gaps g
        where not exists (select 1 from knowledge_gap_vec_stage v
        where v.embedding_set_id=:set_id and v.gap_id=g.id)
        order by g.id fetch first :n rows only""",
        {"set_id": set_id, "n": limit},
    )


async def stage_gap_embeddings(
    conn: Connection, item: EmbeddingSet, ids: list[str], embeddings: list[list[float]]
) -> None:
    await executemany(
        conn,
        """merge into knowledge_gap_vec_stage t
        using (select :set_id set_id,id from knowledge_gaps where id=:id) s
        on (t.embedding_set_id=s.set_id and t.gap_id=s.id)
        when matched then update set t.embedding=:embedding
        when not matched then insert(embedding_set_id,gap_id,embedding)
        values(s.set_id,s.id,:embedding)""",
        [
            {"set_id": item.id, "id": gap_id, "embedding": vectors.as_vector(vector, item.dims)}
            for gap_id, vector in zip(ids, embeddings, strict=True)
        ],
        {"embedding": oracledb.DB_TYPE_VECTOR},
    )


async def activate_gap_embeddings(conn: Connection, set_id: str) -> None:
    await execute(
        conn,
        """update knowledge_gaps g set (embedding,embedding_set_id) =
        (select v.embedding,:set_id from knowledge_gap_vec_stage v
        where v.embedding_set_id=:set_id and v.gap_id=g.id)""",
        {"set_id": set_id},
    )
    await execute(
        conn, "delete from knowledge_gap_vec_stage where embedding_set_id=:id", {"id": set_id}
    )


async def gap_page(conn: Connection, after: str | None, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        "select id,question from knowledge_gaps where (:after is null or id>:after) "
        "order by id fetch first :n rows only",
        {"after": after, "n": limit},
    )


async def replace_gap_embeddings(
    conn: Connection, item: EmbeddingSet, ids: list[str], embeddings: list[list[float]]
) -> None:
    await executemany(
        conn,
        "update knowledge_gaps set embedding=:embedding,embedding_set_id=:set_id where id=:id",
        [
            {"set_id": item.id, "id": gap_id, "embedding": vectors.as_vector(vector, item.dims)}
            for gap_id, vector in zip(ids, embeddings, strict=True)
        ],
        {"embedding": oracledb.DB_TYPE_VECTOR},
    )


async def source_by_url(conn: Connection, url: str) -> dict[str, Any] | None:
    return await one(
        conn,
        "select * from sources where origin_uri=:url and deleted_at is null "
        "and provenance='original' and publisher_document_id is null "
        "order by id fetch first 1 row only",
        {"url": url},
    )


async def url_sources(
    conn: Connection, limit: int, interval_hours: int = 24
) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select s.* from sources s where s.kind='url' and s.provenance='original'
        and s.publisher_document_id is null
        and s.enabled=1 and s.deleted_at is null and s.status not in ('pending','processing')
        and (s.last_checked_at is null or
          coalesce(json_value(s.metadata,'$.learn.next_check_at'
                        returning timestamp with time zone null on error),
                        s.last_checked_at+numtodsinterval(:hours,'HOUR')) <= :cutoff)
        order by s.last_checked_at nulls first,s.id fetch first :n rows only""",
        {
            "n": limit,
            "hours": interval_hours,
            "cutoff": now() + learn.cadence_tolerance(interval_hours),
        },
    )


async def relevance(conn: Connection, vector: list[float], item: EmbeddingSet) -> float:
    row = await one(
        conn,
        f"""select max(1-vector_distance(v.embedding,:q,COSINE)) score
        from {identifier(item.table_name)} v join chunks c on c.id=v.chunk_id
        join sources s on s.id=c.source_id where c.is_current=1 and {EVIDENCE}""",
        {"q": vectors.as_vector(vector, item.dims)},
    )
    return max(0.0, min(1.0, float((row or {}).get("score") or 0)))


async def unanswered(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select m.id,m.created_at,json_value(m.metadata,'$.gap' returning clob) gap,
        (select u.content from messages u where u.thread_id=m.thread_id and u.role='user'
        and u.id<m.id order by u.id desc fetch first 1 row only) question
        from messages m where m.role='assistant' and m.status='completed'
        and json_value(m.metadata,'$.evidence') in ('partial','none')
        and not exists(select 1 from learn_gap_messages g where g.message_id=m.id)
        order by m.id fetch first :n rows only""",
        {"n": limit},
    )


async def grounded_answers(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select m.id,m.created_at,
        (select u.content from messages u where u.thread_id=m.thread_id and u.role='user'
        and u.id<m.id order by u.id desc fetch first 1 row only) question
        from messages m where m.role='assistant' and m.status='completed'
        and json_value(m.metadata,'$.evidence')='grounded'
        and not exists(select 1 from learn_gap_messages g where g.message_id=m.id)
        order by m.id fetch first :n rows only""",
        {"n": limit},
    )


async def answer_gap(
    conn: Connection,
    message: dict[str, Any],
    vector: list[float],
    item: EmbeddingSet,
    threshold: float,
) -> dict[str, Any] | None:
    await learn.lock(conn)
    if (await vectors.active(conn)).id != item.id:
        raise EmbeddingSetChanged
    seen = await one(
        conn, "select gap_id from learn_gap_messages where message_id=:id", {"id": message["id"]}
    )
    if seen:
        return await learn.get(conn, "gaps", seen["gap_id"]) if seen["gap_id"] else None
    match = await one(
        conn,
        """select id,vector_distance(embedding,:q,COSINE) distance
        from knowledge_gaps where embedding_set_id=:set_id
        and state in ('open','searching','candidates','source_added')
        and last_asked_at<=:at
        order by distance,id fetch first 1 row only""",
        {"q": vectors.as_vector(vector, item.dims), "set_id": item.id, "at": message["created_at"]},
    )
    if not (match and match["distance"] is not None and 1 - match["distance"] >= threshold):
        await execute(
            conn,
            "insert into learn_gap_messages(message_id,gap_id) values(:id,null)",
            {"id": message["id"]},
        )
        return None
    gap_id = match["id"]
    await execute(
        conn,
        "update knowledge_gaps set state='answered' where id=:id",
        {"id": gap_id},
    )
    await execute(
        conn,
        "insert into learn_gap_messages(message_id,gap_id) values(:id,:gap)",
        {"id": message["id"], "gap": gap_id},
    )
    return await learn.get(conn, "gaps", gap_id)


async def observe_gap(
    conn: Connection,
    message: dict[str, Any],
    vector: list[float],
    item: EmbeddingSet,
    threshold: float,
) -> dict[str, Any]:
    await learn.lock(conn)
    if (await vectors.active(conn)).id != item.id:
        raise EmbeddingSetChanged
    seen = await one(
        conn, "select gap_id from learn_gap_messages where message_id=:id", {"id": message["id"]}
    )
    if seen:
        return await learn.get(conn, "gaps", seen["gap_id"])
    match = await one(
        conn,
        """select id,vector_distance(embedding,:q,COSINE) distance
        from knowledge_gaps where embedding_set_id=:set_id
        and state in ('open','searching','candidates','source_added')
        order by distance,id fetch first 1 row only""",
        {"q": vectors.as_vector(vector, item.dims), "set_id": item.id},
    )
    if match and match["distance"] is not None and 1 - match["distance"] >= threshold:
        gap_id = match["id"]
        await execute(
            conn,
            """update knowledge_gaps set asked_count=asked_count+1,
            state=case when state='source_added' then 'open' else state end,
            search_attempts=0,
            last_asked_at=greatest(last_asked_at,:at) where id=:id""",
            {"id": gap_id, "at": message["created_at"]},
        )
    else:
        gap_id = new_id()
        await execute(
            conn,
            """insert into knowledge_gaps
            (id,question,description,embedding,embedding_set_id,last_asked_at)
            values(:id,:question,:description,:embedding,:set_id,:at)""",
            {
                "id": gap_id,
                "question": message["question"][:16000],
                "description": (message["gap"] or "")[:16000],
                "embedding": vectors.as_vector(vector, item.dims),
                "set_id": item.id,
                "at": message["created_at"],
            },
        )
    await execute(
        conn,
        "insert into learn_gap_messages(message_id,gap_id) values(:id,:gap)",
        {"id": message["id"], "gap": gap_id},
    )
    return await learn.get(conn, "gaps", gap_id)


async def open_gaps(conn: Connection, limit: int) -> list[dict[str, Any]]:
    current = now()
    tol_sec = int(learn.CADENCE_TOLERANCE.total_seconds())
    return await rows(
        conn,
        """select id,question,description,asked_count,state,
        coalesce(search_attempts,0) search_attempts
        from knowledge_gaps
        where state in ('open','searching')
        and coalesce(search_attempts,0)<3
        and (
            searched_at is null
            or searched_at <= :now - numtodsinterval(
                greatest(1, coalesce(search_attempts,1)) * 86400 - :tol, 'SECOND'
            )
        )
        order by asked_count desc,last_asked_at desc fetch first :n rows only""",
        {"now": current, "tol": tol_sec, "n": limit},
    )


async def searched_gap(conn: Connection, gap_id: str) -> None:
    await execute(
        conn,
        """update knowledge_gaps set searched_at=:now,
        search_attempts=coalesce(search_attempts,0)+1,
        state=case when exists
        (select 1 from learn_inbox i where i.gap_id=knowledge_gaps.id
        and i.state in ('new','accepted'))
        then 'candidates' else 'open' end where id=:id and state!='dismissed'""",
        {"id": gap_id, "now": now()},
    )


async def resolvable_gaps(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        f"""select g.id,g.question,i.source_id from knowledge_gaps g
        join learn_inbox i on i.gap_id=g.id join sources s on s.id=i.source_id
        where g.state in ('open','searching','candidates') and i.state='accepted' and {EVIDENCE}
        and (g.source_added_at is null or i.updated_at>g.source_added_at)
        order by g.id,i.id fetch first :n rows only""",
        {"n": limit},
    )


async def sources_for_guides(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        f"""select s.id,s.title,s.current_version,
        (select count(*) from chunks c where c.source_id=s.id and c.is_current=1) chunks
        from sources s where {EVIDENCE} and not exists(select 1 from learn_guides g
        where g.source_id=s.id and g.version=s.current_version)
        order by chunks asc, s.id fetch first :n rows only""",
        {"n": limit},
    )


async def resolve_gap(conn: Connection, gap_id: str, source_id: str, version: int) -> bool:
    """Recheck availability after retrieval, before recording that a source was added."""
    return bool(
        await execute(
            conn,
            f"""update knowledge_gaps
            set state='source_added',resolved_source_id=:source,source_added_at=systimestamp
            where id=:gap and state in ('open','searching','candidates') and exists
            (select 1 from sources s where s.id=:source and s.current_version=:v
            and {EVIDENCE})""",
            {"source": source_id, "gap": gap_id, "v": version},
        )
    )


async def reopen_unmatched_gap(conn: Connection, gap_id: str) -> None:
    await execute(
        conn,
        """update knowledge_gaps g set state='open'
        where g.id=:gap and g.state='candidates'
        and not exists (
            select 1 from learn_inbox i
            left join sources s on s.id=i.source_id
            where i.gap_id=g.id
            and (
                i.state='new'
                or (
                    i.state='accepted'
                    and (i.source_id is null or s.status in ('pending','processing'))
                )
            )
        )""",
        {"gap": gap_id},
    )


async def sync_gaps(conn: Connection) -> None:
    await learn.sync_inbox(conn)
    await execute(
        conn,
        """update knowledge_gaps g set state='open' where state='candidates'
        and not exists (
            select 1 from learn_inbox i
            left join sources s on s.id=i.source_id
            where i.gap_id=g.id
            and (
                i.state='new'
                or (
                    i.state='accepted'
                    and (i.source_id is null or s.status in ('pending','processing'))
                )
            )
        )""",
    )
    await execute(
        conn,
        """update knowledge_gaps set state='open',resolved_source_id=null
        where state='source_added'
        and source_added_at is not null
        and source_added_at<=systimestamp-interval '7' day""",
    )


async def guide_batches(
    conn: Connection,
    source_id: str,
    version: int,
    guide_tokens: int = 24000,
    *,
    title: str | None = None,
    language: str = "en",
) -> list[list[dict[str, Any]]]:
    all_chunks = await rows(
        conn,
        f"""select c.id,c.source_id,c.version,c.ordinal,c.text_content,
        c.char_start,c.char_end,c.token_estimate
        from chunks c join sources s on s.id=c.source_id
        where c.source_id=:id and c.version=:version and {EVIDENCE}
        order by c.ordinal""",
        {"id": source_id, "version": version},
    )
    if not all_chunks:
        cur = await one(
            conn,
            f"select current_version from sources s where s.id=:id and {EVIDENCE}",
            {"id": source_id},
        )
        if cur and int(cur["current_version"]) != version:
            all_chunks = await rows(
                conn,
                f"""select c.id,c.source_id,c.version,c.ordinal,c.text_content,
                c.char_start,c.char_end,c.token_estimate
                from chunks c join sources s on s.id=c.source_id
                where c.source_id=:id and c.version=:version and {EVIDENCE}
                order by c.ordinal""",
                {"id": source_id, "version": int(cur["current_version"])},
            )
    if not all_chunks:
        return []
    batches: list[list[dict[str, Any]]] = []
    current_batch: list[dict[str, Any]] = []
    from glm.learn.model import guide_input_tokens

    for chunk in all_chunks:
        if (
            current_batch
            and guide_input_tokens(current_batch + [chunk], title, language) > guide_tokens
        ):
            batches.append(current_batch)
            current_batch = []
        current_batch.append(chunk)
    if current_batch:
        batches.append(current_batch)
    return batches


async def guide_batch(
    conn: Connection, source_id: str, version: int, part: int, guide_tokens: int = 24000
) -> list[dict[str, Any]]:
    batches = await guide_batches(conn, source_id, version, guide_tokens)
    return batches[part] if 0 <= part < len(batches) else []


async def backlog_summary(conn: Connection, value: Policy) -> dict[str, Any]:
    # One round trip, including completed guide parts. Missing token estimates are
    # calculated from the actual text, just as they are for a model request.
    records = await rows(
        conn,
        f"""
        select s.id,s.current_version,c.id chunk_id,c.text_content,c.char_start,c.char_end,
        case when g.source_id is not null then 1 else 0 end has_guide,
        case when exists(select 1 from learn_guide_parts p where p.source_id=s.id
          and p.version=s.current_version and p.char_start<=c.char_start and p.char_end>=c.char_end)
          then 1 else 0 end covered
        from sources s left join chunks c on c.source_id=s.id and c.version=s.current_version
        left join learn_guides g on g.source_id=s.id and g.version=s.current_version
        where {EVIDENCE} order by s.id,c.ordinal""",
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in records:
        grouped.setdefault(row["id"], []).append(row)
    done = sum(bool(group[0]["has_guide"]) for group in grouped.values())
    est_calls, est_tokens, largest = 0, 0, 0
    for group in grouped.values():
        if group[0]["has_guide"]:
            continue
        remaining = [r for r in group if r["chunk_id"] and not r["covered"]]
        if remaining:
            toks = sum(estimate_tokens(r["text_content"] or "") for r in remaining)
            n = max(1, math.ceil(toks / value.guide_tokens))
            # JSON references, prompt and returned prose also consume tokens.
            input_tokens = toks + sum(
                estimate_tokens(str(r["chunk_id"]) + str(r["id"])) for r in remaining
            )
            calls = n + (math.ceil((n - 1) / 7) if n > 1 else 0)
            est_calls += calls
            est_tokens += input_tokens + calls * 1600
            largest = max(largest, min(input_tokens, value.guide_tokens) + 1600)
        elif any(r["covered"] for r in group):
            est_calls += 1  # final reduction of saved parts
            est_tokens += 2000
            largest = max(largest, 2000)
    pending = len(grouped) - done
    if value.overview and pending:
        est_calls += 1
        est_tokens += 2000
        largest = max(largest, 2000)
    blocked = bool(
        est_calls and (not value.guides or value.model_calls == 0 or value.model_tokens < largest)
    )
    est_days = (
        None
        if blocked
        else max(
            math.ceil(est_calls / max(1, value.model_calls)),
            math.ceil(est_tokens / max(1, value.model_tokens)),
        )
        if est_calls
        else 0
    )
    return {
        "sources_total": len(grouped),
        "guides_done": done,
        "guides_pending": pending,
        "estimated_calls": est_calls,
        "estimated_tokens": est_tokens,
        "estimated_days": est_days,
        "minimum_daily_tokens": largest,
    }


async def guide_parts(conn: Connection, source_id: str, version: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        "select part_number,char_start,char_end,body from learn_guide_parts "
        "where source_id=:id and version=:v order by part_number",
        {"id": source_id, "v": version},
    )


async def reset_guide_parts(conn: Connection, source_id: str, version: int) -> None:
    for table in ("learn_guide_parts", "learn_guide_reductions"):
        await execute(
            conn,
            f"delete from {table} where source_id=:id and version=:v",
            {"id": source_id, "v": version},
        )


async def save_guide_part(
    conn: Connection,
    source_id: str,
    version: int,
    part: int,
    body: dict[str, Any],
    *,
    char_start: int | None = None,
    char_end: int | None = None,
) -> None:
    await execute(
        conn,
        """insert into learn_guide_parts(source_id,version,part_number,char_start,char_end,body)
        values(:id,:v,:part,:cs,:ce,:body)""",
        {
            "id": source_id,
            "v": version,
            "part": part,
            "cs": char_start,
            "ce": char_end,
            "body": body,
        },
    )


async def save_guide_error(conn: Connection, source_id: str, version: int, error: str) -> None:
    row = await one(
        conn,
        "select metadata from sources where id=:id and publisher_document_id is null",
        {"id": source_id},
    )
    if row is not None:
        meta = dict(row["metadata"] or {})
        learn_meta = dict(meta.get("learn") or {})
        learn_meta["guide_error"] = error[:1000]
        meta["learn"] = learn_meta
        await execute(
            conn,
            "update sources set metadata=:meta,updated_at=systimestamp "
            "where id=:id and publisher_document_id is null",
            {"id": source_id, "meta": meta},
        )
    await learn.save_checkpoint(
        conn, "guide_errors", f"{source_id}:{version}", {"error": error[:1000]}
    )


async def guide_error(conn: Connection, source_id: str, version: int | None = None) -> str | None:
    if version is None:
        row = await one(conn, "select current_version from sources where id=:id", {"id": source_id})
        version = row["current_version"] if row else None
    if version is None:
        return None
    saved = await learn.checkpoint(conn, "guide_errors", f"{source_id}:{version}")
    return str(saved["error"]) if saved and saved.get("error") else None


async def save_guide(conn: Connection, source_id: str, version: int, body: dict[str, Any]) -> None:
    await execute(
        conn,
        """merge into learn_guides t using(select :id id,:v v from dual) s
        on(t.source_id=s.id and t.version=s.v) when not matched then
        insert(source_id,version,body) values(:id,:v,:body)""",
        {"id": source_id, "v": version, "body": body},
    )
    await execute(
        conn,
        "delete from learn_checkpoints where owner_id='guide_errors' and operation_key=:key",
        {"key": f"{source_id}:{version}"},
    )


async def guide(
    conn: Connection, source_id: str, version: int | None = None
) -> dict[str, Any] | None:
    return await one(
        conn,
        """select g.* from learn_guides g join sources s on s.id=g.source_id
        where s.id=:id and s.deleted_at is null
        and g.version=coalesce(cast(:v as number),s.current_version)""",
        {"id": source_id, "v": version},
    )


async def overview_inputs(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        f"""select s.id,s.title,s.current_version,g.body from sources s
        left join learn_guides g on g.source_id=s.id and g.version=s.current_version
        where {EVIDENCE} order by s.id fetch first :n rows only""",
        {"n": limit},
    )


async def overview(conn: Connection) -> dict[str, Any] | None:
    return await one(conn, "select * from learn_overview order by id desc fetch first 1 row only")


async def save_overview(
    conn: Connection, fingerprint: str, count: int, body: dict[str, Any]
) -> None:
    await execute(
        conn,
        "insert into learn_overview(id,fingerprint,source_count,body) values(:id,:hash,:n,:body)",
        {"id": new_id(), "hash": fingerprint, "n": count, "body": body},
    )


async def has_eligible_passages(conn: Connection) -> bool:
    row = await one(
        conn,
        f"""select 1 n from chunks c join sources s on s.id=c.source_id
        where c.is_current=1 and {EVIDENCE}
        fetch first 1 row only""",
    )
    return row is not None


async def question_samples(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        f"""select c.id,c.source_id,c.version,c.text_content,c.char_start,c.char_end
        from chunks c join sources s on s.id=c.source_id where c.is_current=1 and {EVIDENCE}
        and not exists(
            select 1 from learn_questions q
            where (q.chunk_id=c.id)
            or (q.source_id=c.source_id and q.version=c.version
                and q.char_start=c.char_start and q.char_end=c.char_end)
        )
        order by c.ordinal,c.id fetch first :n rows only""",
        {"n": limit},
    )


async def save_question(
    conn: Connection,
    chunk_id: str,
    question: str,
    answer: str,
    *,
    source_id: str | None = None,
    version: int | None = None,
    char_start: int | None = None,
    char_end: int | None = None,
    text_content: str | None = None,
) -> None:
    if source_id is None:
        row = await one(
            conn,
            "select source_id,version,char_start,char_end,text_content from chunks where id=:id",
            {"id": chunk_id},
        )
        if row:
            source_id = row["source_id"]
            version = row["version"]
            char_start = row["char_start"]
            char_end = row["char_end"]
            text_content = row["text_content"]
    text_sha = hashlib.sha256((text_content or "").encode()).hexdigest() if text_content else None
    await execute(
        conn,
        """merge into learn_questions t
        using(select :source_id sid,:version v,:char_start cs,:char_end ce from dual) s
        on(t.source_id=s.sid and t.version=s.v and t.char_start=s.cs and t.char_end=s.ce)
        when not matched then insert(
            id,chunk_id,source_id,version,char_start,char_end,text_sha256,question,answer_text
        ) values(
            :id,:chunk,:source_id,:version,:char_start,:char_end,:sha,:question,:answer
        )""",
        {
            "id": new_id(),
            "chunk": chunk_id,
            "source_id": source_id,
            "version": version,
            "char_start": char_start,
            "char_end": char_end,
            "sha": text_sha,
            "question": question,
            "answer": answer,
        },
    )


async def save_question_failure(conn: Connection, sample: dict[str, Any], error: str) -> None:
    text_sha = hashlib.sha256((sample.get("text_content") or "").encode()).hexdigest()
    await execute(
        conn,
        """merge into learn_questions t
        using(select :source_id sid,:version v,:char_start cs,:char_end ce from dual) s
        on(t.source_id=s.sid and t.version=s.v and t.char_start=s.cs and t.char_end=s.ce)
        when matched then update set retired_reason='verification_failed',last_error=:error
        when not matched then insert(
            id,chunk_id,source_id,version,char_start,char_end,text_sha256,
            question,answer_text,retired_reason,last_error
        ) values(
            :id,:chunk,:source_id,:version,:char_start,:char_end,:sha,
            ' ',' ','verification_failed',:error
        )""",
        {
            "id": new_id(),
            "chunk": sample["id"],
            "source_id": sample["source_id"],
            "version": sample["version"],
            "char_start": sample["char_start"],
            "char_end": sample["char_end"],
            "sha": text_sha,
            "error": error[:1000],
        },
    )


async def sync_questions(conn: Connection) -> None:
    await execute(
        conn,
        """update learn_questions q set retired_reason='superseded'
        where q.retired_reason is null
        and exists(
            select 1 from sources s
            where s.id=q.source_id and s.current_version>q.version
        )""",
    )
    active = await rows(
        conn,
        """select q.id,q.char_start,q.char_end,q.text_sha256,q.answer_text,v.text_content
        from learn_questions q
        join sources s on s.id=q.source_id
        left join source_versions v on v.source_id=q.source_id and v.version=q.version
        where q.retired_reason is null and q.version=s.current_version""",
    )
    for q in active:
        text = q.get("text_content") or ""
        cs = int(q["char_start"] or 0)
        ce = int(q["char_end"] or 0)
        slice_text = text[cs:ce] if 0 <= cs < ce <= len(text) else ""
        sha = hashlib.sha256(slice_text.encode()).hexdigest() if slice_text else ""
        stored_sha = (q.get("text_sha256") or "").strip()
        if (
            not slice_text
            or (stored_sha and sha != stored_sha)
            or (q["answer_text"] not in slice_text)
        ):
            await execute(
                conn,
                "update learn_questions set retired_reason='text_changed' where id=:id",
                {"id": q["id"]},
            )


async def questions(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        f"""select q.* from learn_questions q
        join sources s on s.id=q.source_id
        where q.retired_reason is null and q.version=s.current_version and {EVIDENCE}
        order by q.id fetch first :n rows only""",
        {"n": limit},
    )


async def save_quality(
    conn: Connection,
    run_id: str,
    set_id: str,
    question_ids: list[str],
    k: int,
    recall: float,
    mrr: float,
    drop: float,
) -> dict[str, Any]:
    if not question_ids:
        raise ValueError("quality measurement requires at least one question")
    existing = await one(conn, "select * from learn_quality where run_id=:id", {"id": run_id})
    if existing:
        return learn.public_row(existing)
    previous = await one(
        conn,
        "select * from learn_quality where sample_size>0 and k=:k "
        "order by id desc fetch first 1 row only",
        {"k": k},
    )
    # Compare the same stable question set and k, including across embedding sets.
    comparable = previous is not None and previous["question_ids"] == question_ids
    alert = bool(
        comparable
        and previous is not None
        and (previous["recall"] - recall >= drop or previous["mrr"] - mrr >= drop)
    )
    value = {
        "id": new_id(),
        "run": run_id,
        "set_id": set_id,
        "questions": question_ids,
        "n": len(question_ids),
        "k": k,
        "recall": recall,
        "mrr": mrr,
        "alert": int(alert),
    }
    await execute(
        conn,
        """insert into learn_quality
        (id,run_id,embedding_set_id,question_ids,sample_size,k,recall,mrr,alert)
        values(:id,:run,:set_id,:questions,:n,:k,:recall,:mrr,:alert)""",
        value,
    )
    return await learn.get(conn, "quality", value["id"])


async def housekeeping(
    conn: Connection, inbox_days: int, retention_days: int, limit: int
) -> dict[str, Any]:
    expired = await execute(
        conn,
        """update learn_inbox set state='expired',updated_at=systimestamp
        where state='new' and created_at<systimestamp-numtodsinterval(:days,'DAY')""",
        {"days": inbox_days},
    )
    # A rejected or expired suggestion, or an unanswered added source after 7 days,
    # is not a permanent reason to stop looking.
    await sync_gaps(conn)
    await execute(
        conn,
        "delete from learn_http where checked_at<systimestamp-numtodsinterval(:days,'DAY')",
        {"days": inbox_days},
    )
    deleted = await rows(
        conn,
        """select id from sources where deleted_at is not null
        and deleted_at<systimestamp-numtodsinterval(:days,'DAY')
        order by id fetch first :n rows only""",
        {"days": retention_days, "n": limit},
    )
    purged = 0
    errors: list[str] = []
    for item in deleted:
        await execute(conn, "savepoint glm_learn_purge")
        try:
            await ingestion.delete(conn, item["id"], True)
            purged += 1
        except Exception as exc:
            await execute(conn, "rollback to savepoint glm_learn_purge")
            errors.append(f"purge {item['id']}: {record_failure(exc)}")
    allocated = await one(conn, "select coalesce(sum(bytes),0) bytes from user_segments")
    used = (allocated or {}).get("bytes", 0)
    previous = await one(
        conn,
        """select report,started_at from learn_runs where state in ('completed','budget')
        order by id desc fetch first 1 row only""",
    )
    forecast = None
    if previous:
        from glm.dto import now

        older = previous["report"].get("storage", {}).get("bytes", used)
        days = max(1, (now() - utc(previous["started_at"])).total_seconds() / 86400)
        growth = (used - older) / days
        if growth > 0:
            forecast = max(0, round((20 * 1024**3 - used) / growth, 1))
    return {
        "expired": expired,
        "purged": purged,
        "bytes": used,
        "quota_bytes": 20 * 1024**3,
        "headroom_bytes": max(0, 20 * 1024**3 - used),
        "forecast_days": forecast,
        **({"errors": errors} if errors else {}),
    }


def _first_changed_excerpt(
    cur_text: str, prev_text: str, passages: list[dict[str, Any]]
) -> tuple[str | None, int, int, str]:
    # The longest equal prefix locates the first insertion, replacement or deletion
    # without an O(n*m) diff. Python indexes are Unicode code points.
    common = 0
    for before, after in zip(prev_text, cur_text, strict=False):
        if before != after:
            break
        common += 1
    # Start at the sentence/line containing the change, bounded to a short excerpt.
    boundary = max(
        cur_text.rfind("\n", 0, common),
        cur_text.rfind("。", 0, common),
        cur_text.rfind(". ", 0, common),
    )
    start = boundary + (2 if cur_text[boundary : boundary + 2] == ". " else 1)
    start = max(start, common - 60)
    while start < len(cur_text) and cur_text[start].isspace():
        start += 1
    if start == len(cur_text):
        start = max(0, start - 180)  # deletion at EOF cites the retained ending
    end = min(len(cur_text), max(common + 120, start + 180))
    end = min(end, start + 240)
    chunk_id = next(
        (p["id"] for p in passages if p["char_start"] <= start < p.get("char_end", len(cur_text))),
        None,
    )
    return chunk_id, start, end, cur_text[start:end]


async def changes(conn: Connection, run_id: str, limit: int) -> list[dict[str, Any]]:
    result = await rows(
        conn,
        f"""select s.id,s.title,v.version,v.created_at,v.text_content cur_text,
        (select pv.text_content from source_versions pv
         where pv.source_id=v.source_id and pv.version=v.version-1) prev_text
        from source_versions v join sources s on s.id=v.source_id
        where v.created_at > coalesce((select max(finished_at) from learn_runs
        where id<:id and state in ('completed','budget')), to_timestamp_tz(
        '1970-01-01 00:00:00 +00:00','YYYY-MM-DD HH24:MI:SS TZH:TZM')) and {EVIDENCE}
        order by v.created_at,s.id fetch first :n rows only""",
        {"id": run_id, "n": limit},
    )
    for item in result:
        cur_text = item.pop("cur_text") or ""
        prev_text = item.pop("prev_text") or ""
        _, start, end, quote = _first_changed_excerpt(cur_text, prev_text, [])
        item.update(char_start=start, char_end=end, quote=quote)
        if prev_text:
            _, before_start, before_end, before_quote = _first_changed_excerpt(
                prev_text, cur_text, []
            )
            item["previous"] = {
                "version": item["version"] - 1,
                "char_start": before_start,
                "char_end": before_end,
                "text": before_quote,
            }
    return result


def fingerprint(items: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        "|".join(f"{x['id']}:{x['current_version']}" for x in items).encode()
    ).hexdigest()


async def digest_text(conn: Connection, source_id: str) -> dict[str, Any]:
    row = await one(
        conn,
        """select s.id,s.title,s.status,s.provenance,v.text_content text
        from sources s left join source_versions v
        on v.source_id=s.id and v.version=s.current_version
        where s.id=:id and s.deleted_at is null and s.provenance='derived'
        and json_value(s.metadata,'$.learn.kind')='digest'""",
        {"id": source_id},
    )
    if row is None:
        raise KeyError(source_id)
    return row


async def evidence(
    conn: Connection, source_id: str, version: int, start: int, end: int
) -> dict[str, Any]:
    row = await one(
        conn,
        """select s.id,s.title,s.provenance,v.version,v.text_content
        from sources s join source_versions v on v.source_id=s.id where s.id=:id
        and v.version=:v and s.provenance='original' and s.enabled=1 and s.deleted_at is null""",
        {"id": source_id, "v": version},
    )
    if row is None:
        raise KeyError(source_id)
    text = row.pop("text_content") or ""
    if not 0 <= start < end <= len(text) or end - start > 8000:
        raise ValueError("Invalid evidence character range")
    return {**row, "char_start": start, "char_end": end, "text": text[start:end]}


async def summary_counts(conn: Connection) -> dict[str, Any]:
    result = await one(
        conn,
        """select
        (select count(*) from learn_inbox where state='new') inbox,
        (select count(*) from knowledge_gaps where state in ('open','searching','candidates')) gaps
        from dual""",
    )
    assert result is not None
    return result


async def reduction(
    conn: Connection, source_id: str, version: int, level: int, batch: int
) -> str | None:
    row = await one(
        conn,
        """select summary from learn_guide_reductions where source_id=:id
        and version=:v and tree_level=:tree_level and batch_number=:batch""",
        {"id": source_id, "v": version, "tree_level": level, "batch": batch},
    )
    return row["summary"] if row else None


async def save_reduction(
    conn: Connection, source_id: str, version: int, level: int, batch: int, summary: str
) -> None:
    await execute(
        conn,
        """insert into learn_guide_reductions
        (source_id,version,tree_level,batch_number,summary)
        values(:id,:v,:tree_level,:batch,:summary)""",
        {"id": source_id, "v": version, "tree_level": level, "batch": batch, "summary": summary},
    )
