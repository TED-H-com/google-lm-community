"""Studio SQL. Publication and checkpoint writes are fenced by the queue lease."""

import hmac
import json
import secrets
from typing import Any

from glm.db.sql import Connection, error_code, execute, identifier, one, pagination, rows
from glm.dto import Job, ScheduleSpec, new_id, now
from glm.store import jobs, schedules
from glm.studio.settings import StudioSettings
from glm.studio.types import Create, Parameters, Regenerate, Template

CONTENT_PARAM_KEYS = (
    "source_ids",
    "length",
    "focus",
    "audience",
    "model",
    "instruction",
    "template_id",
    "things",
    "dimensions",
    "fields",
    "speech_profile",
    "hosts",
    "tone",
    "pronunciation",
    "duration_minutes",
)


def _strip_studio_prefix(name: str) -> str:
    while name.startswith("studio:"):
        name = name.removeprefix("studio:")
    return name


def _full_schedule_name(name: str) -> str:
    return f"studio:{_strip_studio_prefix(name)}"


async def artifact_schedules(conn: Connection, artifact: dict[str, Any]) -> list[str]:
    matched = await rows(
        conn,
        """select id, name, payload from schedules
        where kind='studio.scheduled'
        and (json_value(payload, '$.artifact_id')=:aid
             or (json_value(payload, '$.artifact_id') is null and name=:by_id))
        order by id""",
        {
            "by_id": _full_schedule_name(artifact["id"]),
            "aid": artifact["id"],
        },
    )
    return [_strip_studio_prefix(r["name"]) for r in matched]


async def get(conn: Connection, artifact_id: str, *, steps: bool = True) -> dict[str, Any]:
    row = await one(
        conn,
        """select a.*,j.state job_state,j.progress,j.last_error from artifacts a
        left join jobs j on j.id=a.job_id where a.id=:id""",
        {"id": artifact_id},
    )
    if row is None:
        raise KeyError(artifact_id)
    if row["state"] != "ready":
        row["state"] = (
            row["job_state"] if row["job_state"] in {"failed", "cancelled"} else row["state"]
        )
    else:
        row["last_error"] = None
    row.pop("job_state")
    row["parts"] = (
        await rows(
            conn,
            """select step_key,content,blob_sha256 from studio_steps
            where artifact_id=:id and blob_sha256 is not null order by step_key""",
            {"id": artifact_id},
        )
        if steps
        else []
    )
    row["schedules"] = await artifact_schedules(conn, row)
    return row


async def listing(conn: Connection, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
    result = await rows(
        conn,
        """select a.id,a.kind,a.title,a.language,a.provenance,a.created_at,a.job_id,
        case when a.state<>'ready' and j.state in ('cancelled','failed') then j.state
        else a.state end state,j.progress,
        case when a.state='ready' then null else j.last_error end last_error from artifacts a
        left join jobs j on a.job_id=j.id where (:page_cursor is null or a.id>:page_cursor)
        order by a.id fetch first :page_limit rows only""",
        pagination(limit, cursor),
    )
    return {
        "items": result[:limit],
        "next_cursor": result[limit - 1]["id"] if len(result) > limit else None,
    }


async def create(
    conn: Connection, body: Create, actor: str, *, origin_key: str | None = None
) -> dict[str, Any]:
    from glm.store import notebook
    from glm.studio.registry import kinds

    if body.kind not in kinds():
        raise ValueError("Unknown artifact kind")
    if origin_key:
        existing = await one(
            conn, "select id from artifacts where origin_key=:k", {"k": origin_key}
        )
        if existing:
            return await get(conn, existing["id"])
    meta = await notebook.get(conn)
    language = body.language or (meta.settings.get("language", "en") if meta else "en")
    if language not in {"en", "zh-Hant"}:
        language = "zh-Hant" if str(language).startswith("zh") else "en"
    params = body.parameters.model_copy(deep=True)
    if params.template_id:
        template = await one(
            conn,
            "select instruction from studio_templates where id=:id",
            {"id": params.template_id},
        )
        if template is None:
            raise KeyError(params.template_id)
        params.instruction = template["instruction"]
    if body.kind == "custom" and not params.instruction.strip():
        raise ValueError("Custom artifacts require an instruction or template")
    artifact_id = new_id()
    job = await jobs.enqueue(
        conn, "studio.generate", {"artifact_id": artifact_id}, created_by=actor
    )
    await execute(
        conn,
        """insert into artifacts(id,kind,title,language,parameters,job_id,origin_key)
        values(:id,:k,:t,:l,:p,:j,:o)""",
        {
            "id": artifact_id,
            "k": body.kind,
            "t": body.title or kinds()[body.kind].label(language),
            "l": language,
            "p": params.model_dump(mode="json"),
            "j": job.id,
            "o": origin_key,
        },
    )
    return await get(conn, artifact_id)


async def fence(conn: Connection, job: Job, artifact_id: str) -> None:
    owned = await one(
        conn, f"select id from jobs where {jobs.OWNED} for update", jobs.ownership(job)
    )
    if not owned:
        raise jobs.LeaseLost(job.id)
    row = await one(
        conn, "select job_id,state from artifacts where id=:id for update", {"id": artifact_id}
    )
    if not row or row["job_id"] != job.id or row["state"] == "cancelled":
        raise jobs.LeaseLost(job.id)


async def checkpoints(conn: Connection, artifact_id: str) -> dict[str, Any]:
    return {
        r["step_key"]: r["content"]
        for r in await rows(
            conn,
            "select step_key,content from studio_steps where artifact_id=:id",
            {"id": artifact_id},
        )
    }


async def checkpoint(
    conn: Connection, job: Job, artifact_id: str, key: str, content: dict, sha: str | None = None
) -> str | None:
    await fence(conn, job, artifact_id)
    prev = await one(
        conn,
        "select blob_sha256 from studio_steps where artifact_id=:id and step_key=:k",
        {"id": artifact_id, "k": key},
    )
    old_sha = prev["blob_sha256"].strip() if prev and prev.get("blob_sha256") else None
    new_sha = sha.strip() if sha else None
    await execute(
        conn,
        """merge into studio_steps t
        using (select :id artifact_id, :k step_key from dual) s
        on (t.artifact_id=s.artifact_id and t.step_key=s.step_key)
        when matched then update set content=:c, blob_sha256=:sha, created_at=systimestamp
        when not matched then insert(artifact_id,step_key,content,blob_sha256)
        values(:id,:k,:c,:sha)""",
        {"id": artifact_id, "k": key, "c": content, "sha": sha},
    )
    await execute(
        conn,
        "update artifacts set state='running',updated_at=systimestamp where id=:id",
        {"id": artifact_id},
    )
    replaced = old_sha if (old_sha and old_sha != new_sha) else None
    return replaced


async def _blob_unreferenced_where(conn: Connection) -> str:
    """Discover owners, including future feature FKs and legacy hash columns.

    Conservatively retain any SHA-shaped column reference and active job payload
    reference. A feature never needs registering in Studio to own a blob.
    """
    owners = await rows(
        conn,
        """select cc.table_name, cc.column_name from user_constraints fk
        join user_constraints pk on pk.constraint_name=fk.r_constraint_name
        join user_cons_columns cc on cc.constraint_name=fk.constraint_name
        where fk.constraint_type='R' and pk.table_name='BLOBS'
        union
        select table_name,column_name from user_tab_columns
        where table_name<>'BLOBS' and column_name like '%SHA%'
        and data_type in ('CHAR','VARCHAR2') and char_length>=64""",
    )
    clauses = [
        f"not exists(select 1 from {identifier(r['table_name'])} owner_ "
        f"where owner_.{identifier(r['column_name'])}=b.sha256)"
        for r in owners
    ]
    clauses.append(
        """not exists(select 1 from jobs j where j.state in ('queued','running')
        and instr(json_serialize(j.payload returning clob),trim(b.sha256))>0)"""
    )
    return " and ".join(clauses)


async def _purge_unreferenced_blobs(conn: Connection, hashes: list[str]) -> None:
    unique = sorted({h.strip() for h in hashes if h and h.strip()})
    if not unique:
        return
    predicate = await _blob_unreferenced_where(conn)
    try:
        await execute(
            conn,
            f"""delete from blobs b where b.sha256 in
            (select sha from json_table(:hashes,'$[*]' columns(sha varchar2(64) path '$')))
            and {predicate}""",
            {"hashes": json.dumps(unique)},
        )
    except Exception as exc:
        if error_code(exc) not in (2292, 60):
            raise


async def sweep_orphan_blobs(conn: Connection, *, min_age_seconds: float = 0.0) -> int:
    """Sweep blobs that have no owner in any table or active ingest job."""
    predicate = await _blob_unreferenced_where(conn)
    orphan_rows = await rows(
        conn,
        f"""select b.sha256 from blobs b
        where {predicate}
        and (:min_age <= 0 or b.created_at <= systimestamp - numtodsinterval(:min_age, 'SECOND'))
        order by b.created_at fetch first 100 rows only
        """,
        {"min_age": float(min_age_seconds)},
    )
    hashes = [r["sha256"] for r in orphan_rows if r.get("sha256")]
    if hashes:
        await _purge_unreferenced_blobs(conn, hashes)
    return len(hashes)


async def enforce_schedule_retention(
    conn: Connection,
    sched_name: str,
    *,
    scheduled_keep: int | None = None,
) -> list[str]:
    """Prune stale ready and failed/cancelled scheduled runs and return candidate blob hashes."""
    if not sched_name:
        return []
    keep = scheduled_keep if scheduled_keep is not None else StudioSettings().studio_scheduled_keep
    raw_name = _strip_studio_prefix(sched_name)
    full_name = _full_schedule_name(raw_name)
    candidate_blobs: list[str] = []

    # 1. Bound ready runs to `keep`
    ready_runs = await rows(
        conn,
        """select id from artifacts where state='ready'
        and json_value(parameters,'$.schedule_name') in (:raw_n, :full_n)
        order by created_at desc, id desc""",
        {"raw_n": raw_name, "full_n": full_name},
    )
    stale_ready_ids = [r["id"] for r in ready_runs[keep:]]

    # 2. Synchronize lease-expired failed/cancelled jobs onto artifacts.state, then bound
    # failed/cancelled runs to `keep` and strip speech:% segments from superseded runs
    await execute(
        conn,
        """update artifacts a set state = (
            select j.state from jobs j where j.id = a.job_id
        ), updated_at = systimestamp
        where a.state not in ('ready', 'failed', 'cancelled')
        and json_value(a.parameters, '$.schedule_name') in (:raw_n, :full_n)
        and exists (
            select 1 from jobs j
            where j.id = a.job_id and j.state in ('failed', 'cancelled')
        )""",
        {"raw_n": raw_name, "full_n": full_name},
    )
    failed_runs = await rows(
        conn,
        """select id from artifacts where state in ('failed','cancelled')
        and json_value(parameters,'$.schedule_name') in (:raw_n, :full_n)
        order by created_at desc, id desc""",
        {"raw_n": raw_name, "full_n": full_name},
    )
    stale_failed_ids = [r["id"] for r in failed_runs[keep:]]
    superseded_failed_ids = [r["id"] for r in failed_runs[1:keep]]

    for sup_id in superseded_failed_ids:
        seg_rows = await rows(
            conn,
            """select blob_sha256 from studio_steps
            where artifact_id=:id and step_key like 'speech:%' and blob_sha256 is not null""",
            {"id": sup_id},
        )
        if seg_rows:
            candidate_blobs.extend(r["blob_sha256"] for r in seg_rows)
            await execute(
                conn,
                "delete from studio_steps where artifact_id=:id and step_key like 'speech:%'",
                {"id": sup_id},
            )

    for stale_id in stale_ready_ids + stale_failed_ids:
        step_blobs = await rows(
            conn,
            """select blob_sha256 from studio_steps
            where artifact_id=:id and blob_sha256 is not null""",
            {"id": stale_id},
        )
        candidate_blobs.extend(r["blob_sha256"] for r in step_blobs)
        await execute(conn, "delete from artifacts where id=:id", {"id": stale_id})

    return candidate_blobs


async def publish(
    conn: Connection,
    job: Job,
    artifact_id: str,
    content: dict,
    markdown: str,
    citations: list[dict],
    accounting: dict,
    *,
    scheduled_keep: int | None = None,
) -> None:
    await fence(conn, job, artifact_id)
    await execute(
        conn,
        """update artifacts set state='ready',content=:c,markdown=:m,citations=:refs,
        accounting=:a,updated_at=systimestamp where id=:id""",
        {"id": artifact_id, "c": content, "m": markdown, "refs": citations, "a": accounting},
    )


async def post_publish_cleanup(
    conn: Connection,
    artifact_id: str,
    *,
    scheduled_keep: int | None = None,
) -> list[str]:
    """Remove speech:% step rows and prune stale scheduled runs without locking the job row."""
    candidate_blobs: list[str] = []
    seg_rows = await rows(
        conn,
        """select blob_sha256 from studio_steps
        where artifact_id=:id and step_key like 'speech:%' and blob_sha256 is not null""",
        {"id": artifact_id},
    )
    if seg_rows:
        candidate_blobs.extend(r["blob_sha256"] for r in seg_rows)
        await execute(
            conn,
            "delete from studio_steps where artifact_id=:id and step_key like 'speech:%'",
            {"id": artifact_id},
        )

    art_row = await one(
        conn,
        "select json_value(parameters,'$.schedule_name') sched from artifacts where id=:id",
        {"id": artifact_id},
    )
    sched_name = art_row["sched"] if art_row else None
    if sched_name:
        candidate_blobs.extend(
            await enforce_schedule_retention(conn, sched_name, scheduled_keep=scheduled_keep)
        )
    return candidate_blobs


async def cancel(conn: Connection, artifact_id: str) -> dict[str, Any]:
    # Serialize with resume before reading even a null job_id.
    await one(conn, "select id from notebook for update")
    artifact = await get(conn, artifact_id, steps=False)
    if artifact["state"] in {"ready", "failed"}:
        return await get(conn, artifact_id)
    # Also revoke a stale live lease on an already cancelled artifact.
    job = await jobs.cancel(conn, artifact["job_id"]) if artifact["job_id"] else None
    if job is None or job.state == "cancelled":
        await execute(
            conn,
            """update artifacts set state='cancelled'
            where id=:id and state in ('queued','running')""",
            {"id": artifact_id},
        )
    return await get(conn, artifact_id)


async def resume(conn: Connection, artifact_id: str, actor: str) -> dict[str, Any]:
    await one(conn, "select id from notebook for update")
    artifact = await get(conn, artifact_id, steps=False)
    # Lock the old job before the artifact, consistently with checkpoint/cancel.
    await one(conn, "select id from jobs where id=:id for update", {"id": artifact["job_id"]})
    await one(conn, "select id from artifacts where id=:id for update", {"id": artifact_id})
    artifact = await get(conn, artifact_id, steps=False)
    if artifact["state"] not in {"cancelled", "failed"}:
        raise ValueError("Only failed or cancelled artifacts can resume")
    job = await jobs.enqueue(
        conn, "studio.generate", {"artifact_id": artifact_id}, created_by=actor
    )
    await execute(
        conn,
        "update artifacts set state='queued',job_id=:j where id=:id",
        {"j": job.id, "id": artifact_id},
    )
    return await get(conn, artifact_id)


async def regenerate(
    conn: Connection,
    artifact_id: str,
    body: Regenerate | Create | None,
    actor: str,
) -> dict[str, Any]:
    previous = await get(conn, artifact_id, steps=False)
    prev_params = previous.get("parameters") or {}
    clean_params = {k: prev_params[k] for k in CONTENT_PARAM_KEYS if k in prev_params}
    if body and body.parameters is not None:
        supplied = body.parameters.model_dump(exclude_unset=True)
        for k in CONTENT_PARAM_KEYS:
            if k in supplied:
                clean_params[k] = supplied[k]
    # Regenerate from the resolved instruction, including edits. The form may
    # echo the original template ID. Only a different ID selects a new template.
    if clean_params.get("template_id") == prev_params.get("template_id"):
        clean_params.pop("template_id", None)
    params = Parameters.model_validate(
        {
            **clean_params,
            "notify": False,
            "schedule_name": None,
            "changed_since": None,
        },
        extra="ignore",
    )
    create_body = Create(
        kind=(body.kind if body and body.kind else previous["kind"]),
        title=(body.title if body and body.title else previous["title"]),
        language=(body.language if body and body.language else previous["language"]),
        parameters=params,
    )
    return await create(conn, create_body, actor)


async def delete(conn: Connection, artifact_id: str, *, delete_schedule: bool = False) -> None:
    await get(conn, artifact_id, steps=False)
    if delete_schedule:
        await execute(
            conn,
            """delete from schedules where kind='studio.scheduled'
            and (json_value(payload, '$.artifact_id')=:aid
                 or (json_value(payload, '$.artifact_id') is null and name=:by_id))""",
            {"aid": artifact_id, "by_id": _full_schedule_name(artifact_id)},
        )
    step_blobs = await rows(
        conn,
        "select blob_sha256 from studio_steps where artifact_id=:id and blob_sha256 is not null",
        {"id": artifact_id},
    )
    await cancel(conn, artifact_id)
    await execute(conn, "delete from artifacts where id=:id", {"id": artifact_id})
    await _purge_unreferenced_blobs(conn, [r["blob_sha256"] for r in step_blobs])


def _evidence_query(params: Parameters, include_empty: bool) -> tuple[str, dict[str, Any]]:
    """Extraction also needs eligible sources with no current passages in the same snapshot."""
    join = "left join" if include_empty else "join"
    clause = f"""from sources s {join} chunks c on c.source_id=s.id and c.is_current=1
        where s.deleted_at is null and s.enabled=1
        and s.status='ready' and s.provenance='original'
        and (:since is null or s.last_changed_at>=
            to_timestamp_tz(:since,'YYYY-MM-DD"T"HH24:MI:SS.FF6TZH:TZM'))
        and (:all_sources=1 or s.id in (select id from json_table(:ids,'$[*]'
        columns(id varchar2(26) path '$'))))"""
    binds = {
        "since": params.changed_since.isoformat(timespec="microseconds")
        if params.changed_since
        else None,
        "all_sources": int(params.source_ids is None),
        "ids": json.dumps(params.source_ids or []),
    }
    return clause, binds


async def evidence_stats(
    conn: Connection, params: Parameters, *, include_empty: bool = False
) -> dict[str, int]:
    """Aggregate source count, chunk count, and stored token count without reading CLOBs."""
    clause, binds = _evidence_query(params, include_empty)
    row = await one(
        conn,
        """select count(distinct s.id) source_count,
        count(c.id) passage_count,
        nvl(sum(nvl(c.token_estimate, c.char_end - c.char_start)), 0) source_tokens """
        + clause,
        binds,
    )
    assert row is not None
    return {
        "source_count": int(row["source_count"] or 0),
        "passage_count": int(row["passage_count"] or 0),
        "source_tokens": int(row["source_tokens"] or 0),
    }


async def evidence(
    conn: Connection,
    params: Parameters,
    token_limit: int | None = None,
    *,
    include_empty: bool = False,
) -> list[dict[str, Any]]:
    """One snapshot query; check size before loading large CLOBs into process memory."""
    clause, binds = _evidence_query(params, include_empty)
    if token_limit is not None:
        size = await one(
            conn,
            "select sum(nvl(c.token_estimate,c.char_end-c.char_start)) tokens " + clause,
            binds,
        )
        if size and (size["tokens"] or 0) > token_limit:
            raise ValueError("Notebook exceeds total token budget; select fewer sources")
    return await rows(
        conn,
        """select c.id chunk_id,s.id source_id,c.version,c.char_start,c.char_end,
        c.page_from,c.page_to,c.heading_path,c.text_content quote,
        s.title source_title,s.kind source_kind,s.provenance """
        + clause
        + " order by s.id,c.ordinal",
        binds,
    )


async def template_list(conn: Connection) -> dict[str, Any]:
    return {
        "items": await rows(conn, "select * from studio_templates order by id"),
        "next_cursor": None,
    }


async def template_save(conn: Connection, body: Template) -> dict[str, Any]:
    tid = new_id()
    await execute(
        conn,
        "insert into studio_templates(id,title,instruction) values(:id,:t,:i)",
        {"id": tid, "t": body.title, "i": body.instruction},
    )
    return {"id": tid, **body.model_dump()}


async def template_delete(conn: Connection, tid: str) -> None:
    await execute(conn, "delete from studio_templates where id=:id", {"id": tid})


async def feed_secret(
    conn: Connection, *, rotate: bool = False, create_if_missing: bool = False
) -> str | None:
    if not rotate:
        row = await one(conn, "select secret from studio_feed where singleton=1")
        if row:
            return row["secret"]
        if not create_if_missing:
            return None
    secret = secrets.token_urlsafe(32)
    await execute(
        conn,
        """merge into studio_feed t using (select 1 id from dual) s
        on(t.singleton=s.id) when matched then update set secret=:v
        when not matched then insert(singleton,secret) values(1,:v)""",
        {"v": secret},
    )
    return secret


async def audio_part(conn: Connection, artifact_id: str) -> dict[str, Any] | None:
    art = await one(conn, "select state from artifacts where id=:id", {"id": artifact_id})
    if art is None:
        raise KeyError(artifact_id)
    if art["state"] != "ready":
        return None
    step = await one(
        conn,
        """select content, blob_sha256 from studio_steps
        where artifact_id=:id and step_key='audio'""",
        {"id": artifact_id},
    )
    return step["content"] if step and step.get("blob_sha256") else None


async def feed_valid(conn: Connection, token: str) -> bool:
    secret = await feed_secret(conn)
    return secret is not None and hmac.compare_digest(secret.encode(), token.encode())


async def feed_items(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select a.id,a.title,a.language,a.created_at,s.content from artifacts a
        join studio_steps s on s.artifact_id=a.id and s.step_key='audio'
        where a.state='ready' order by a.created_at desc fetch first 200 rows only""",
    )


async def note_id(conn: Connection, artifact_id: str, source_id: str) -> None:
    await execute(
        conn,
        "update artifacts set note_source_id=:s where id=:id",
        {"s": source_id, "id": artifact_id},
    )


async def note_alive(conn: Connection, source_id: str) -> bool:
    row = await one(
        conn,
        "select id from sources where id=:id and deleted_at is null",
        {"id": source_id},
    )
    return row is not None


async def lock_note(conn: Connection, artifact_id: str) -> dict[str, Any]:
    # Ingestion needs the notebook lock. Take it before the artifact, as resume and delete do.
    await one(conn, "select id from notebook for update")
    await one(conn, "select id from artifacts where id=:id for update", {"id": artifact_id})
    return await get(conn, artifact_id)


async def last_scheduled(conn: Connection, name: str) -> Any:
    row = await one(
        conn,
        """select max(created_at) at_time from artifacts where state='ready'
        and json_value(parameters,'$.schedule_name')=:n""",
        {"n": name},
    )
    return row["at_time"] if row else None


async def draft(
    conn: Connection, job: Job, artifact_id: str, content: dict, citations: list[dict]
) -> None:
    await fence(conn, job, artifact_id)
    await execute(
        conn,
        "update artifacts set content=:c,citations=:refs where id=:id",
        {"c": content, "refs": citations, "id": artifact_id},
    )


async def source_options(conn: Connection, limit: int = 50, cursor: str | None = None) -> dict:
    result = await rows(
        conn,
        """select id,title from sources where deleted_at is null
        and status='ready' and enabled=1 and provenance='original'
        and (:page_cursor is null or id>:page_cursor)
        order by id fetch first :page_limit rows only""",
        pagination(limit, cursor),
    )
    return {
        "items": result[:limit],
        "next_cursor": result[limit - 1]["id"] if len(result) > limit else None,
    }


async def audio_segment_refs(
    conn: Connection, artifact_id: str, step_keys: list[str] | None = None
) -> list[dict]:
    fetched = await rows(
        conn,
        """select step_key,content,blob_sha256 from studio_steps
        where artifact_id=:id and step_key like 'speech:%' and blob_sha256 is not null
        order by step_key""",
        {"id": artifact_id},
    )
    if step_keys is None:
        return fetched
    by_key = {r["step_key"]: r for r in fetched}
    return [by_key[k] for k in step_keys if k in by_key]


async def record_call(
    job: Job, conn: Connection, artifact_id: str, key: str, content: dict
) -> None:
    await fence(conn, job, artifact_id)
    await execute(
        conn,
        """update studio_steps set content=:c
        where artifact_id=:id and step_key=:k""",
        {"c": content, "id": artifact_id, "k": key},
    )


async def _find_schedule(
    conn: Connection, id_or_name: str, *, for_update: bool = False
) -> dict[str, Any] | None:
    short = _strip_studio_prefix(id_or_name)
    full = _full_schedule_name(short)
    found = await one(
        conn,
        """select id from schedules
        where kind='studio.scheduled'
        and (id=:val or name=:full or name=:val or json_value(payload, '$.name')=:short)
        order by case when id=:val then 0 else 1 end
        fetch first 1 rows only""",
        {"val": id_or_name, "full": full, "short": short},
    )
    if found is None:
        return None
    lock = " for update" if for_update else ""
    return await one(conn, f"select * from schedules where id=:id{lock}", {"id": found["id"]})


async def reconcile_schedules(conn: Connection, threshold: int = 3) -> None:
    """Reconcile terminal outcomes of scheduled dispatches and runs not yet recorded."""
    sched_rows = await rows(
        conn,
        "select * from schedules where kind='studio.scheduled' order by id",
    )
    for row in sched_rows:
        payload = dict(row.get("payload") or {})
        short_name = _strip_studio_prefix(str(payload.get("name") or row["name"]))
        full_name = _full_schedule_name(short_name)
        recorded: dict[str, str] = dict(payload.get("recorded_outcomes") or {})

        dispatch_rows = await rows(
            conn,
            """select id, state, last_error from jobs
            where kind='studio.scheduled'
            and state in ('failed', 'cancelled')
            and (dedupe_key=:dedupe
                 or json_value(payload, '$.name') in (:short, :full))
            order by id""",
            {"dedupe": f"schedule:{row['id']}", "short": short_name, "full": full_name},
        )
        art_rows = await rows(
            conn,
            """select a.id, a.state art_state, j.state job_state, j.last_error
            from artifacts a left join jobs j on j.id=a.job_id
            where json_value(a.parameters, '$.schedule_name') in (:short, :full)
            order by a.id""",
            {"short": short_name, "full": full_name},
        )

        outcomes: list[tuple[str, str, str, str | None]] = []
        for dj in dispatch_rows:
            outcomes.append(
                (
                    dj["id"],
                    f"dispatch:{dj['id']}",
                    "failed",
                    dj.get("last_error") or f"Dispatch {dj['state']}",
                )
            )
        for ar in art_rows:
            if ar["art_state"] == "ready":
                outcomes.append((ar["id"], f"artifact:{ar['id']}", "ready", None))
            elif ar["art_state"] in ("failed", "cancelled") or ar["job_state"] in (
                "failed",
                "cancelled",
            ):
                outcomes.append(
                    (
                        ar["id"],
                        f"artifact:{ar['id']}",
                        "failed",
                        ar.get("last_error") or f"Run {ar['job_state'] or ar['art_state']}",
                    )
                )

        outcomes.sort(key=lambda item: item[0])
        failures = int(payload.get("consecutive_failures") or 0)
        enabled = int(row["enabled"])
        paused_reason = payload.get("paused_reason")
        dirty = False
        for _, key, status, err in outcomes:
            if recorded.get(key) == status:
                continue
            recorded[key] = status
            dirty = True
            if status == "ready":
                failures = 0
                paused_reason = None
            else:
                failures += 1
                if failures >= threshold:
                    enabled = 0
                    detail = f": {err}" if err else ""
                    paused_reason = (
                        f"Paused automatically after {failures} consecutive failures{detail}"
                    )
        if dirty:
            payload["recorded_outcomes"] = recorded
            payload["consecutive_failures"] = failures
            payload["paused_reason"] = paused_reason
            await execute(
                conn,
                "update schedules set enabled=:e, payload=:p where id=:id",
                {"e": enabled, "p": payload, "id": row["id"]},
            )
            cand_blobs = await enforce_schedule_retention(conn, short_name)
            if cand_blobs:
                await _purge_unreferenced_blobs(conn, cand_blobs)


async def _enrich_schedule(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload") or {}
    short_name = _strip_studio_prefix(str(payload.get("name") or row["name"]))
    full_name = _full_schedule_name(short_name)
    last_art = await one(
        conn,
        """select a.id,a.kind,a.title,a.created_at,a.accounting,
        case when a.state<>'ready' and j.state in ('cancelled','failed') then j.state
        else a.state end state,
        case when a.state='ready' then null else j.last_error end last_error
        from artifacts a left join jobs j on j.id=a.job_id
        where json_value(a.parameters,'$.schedule_name') in (:short,:full)
        order by a.id desc fetch first 1 rows only""",
        {"short": short_name, "full": full_name},
    )
    return {
        "id": row["id"],
        "name": short_name,
        "artifact_id": payload.get("artifact_id"),
        "enabled": bool(row["enabled"]),
        "paused_reason": payload.get("paused_reason"),
        "consecutive_failures": int(payload.get("consecutive_failures") or 0),
        "spec": row["spec"],
        "weekday": payload.get("weekday"),
        "timezone": payload.get("timezone") or (row["spec"] or {}).get("timezone", "UTC"),
        "changed_only": bool(payload.get("changed_only", True)),
        "request": payload.get("request") or {},
        "last_run_at": row["last_run_at"],
        "next_run_at": row["next_run_at"],
        "last_artifact": last_art,
    }


async def schedule_list(conn: Connection) -> dict[str, Any]:
    await reconcile_schedules(conn)
    raw_rows = await rows(
        conn,
        "select * from schedules where kind='studio.scheduled' order by id",
    )
    items = [await _enrich_schedule(conn, r) for r in raw_rows]
    return {"items": items, "next_cursor": None}


async def schedule_set_enabled(
    conn: Connection,
    id_or_name: str,
    enabled: bool,
    *,
    paused_reason: str | None = None,
    consecutive_failures: int | None = None,
) -> dict[str, Any]:
    await reconcile_schedules(conn)
    row = await _find_schedule(conn, id_or_name, for_update=True)
    if row is None:
        raise KeyError(id_or_name)
    payload = dict(row.get("payload") or {})
    if enabled:
        payload["paused_reason"] = None
        payload["consecutive_failures"] = 0
        spec = ScheduleSpec.model_validate(row["spec"], extra="ignore")
        upcoming = schedules.next_run(spec, now())
    else:
        if paused_reason is not None:
            payload["paused_reason"] = paused_reason
        if consecutive_failures is not None:
            payload["consecutive_failures"] = consecutive_failures
        upcoming = row["next_run_at"]
    await execute(
        conn,
        """update schedules set enabled=:e, payload=:p, next_run_at=:next_
        where id=:id""",
        {"e": int(enabled), "p": payload, "next_": upcoming, "id": row["id"]},
    )
    updated = await one(conn, "select * from schedules where id=:id", {"id": row["id"]})
    assert updated is not None
    return await _enrich_schedule(conn, updated)


async def schedule_delete(conn: Connection, id_or_name: str) -> None:
    row = await _find_schedule(conn, id_or_name)
    if row is None:
        raise KeyError(id_or_name)
    await execute(conn, "delete from schedules where id=:id", {"id": row["id"]})


async def schedule_record_outcome(
    conn: Connection,
    schedule_name: str,
    *,
    succeeded: bool,
    error: str | None = None,
    outcome_key: str | None = None,
    threshold: int = 3,
) -> dict[str, Any] | None:
    row = await _find_schedule(conn, schedule_name, for_update=True)
    if row is None:
        return None
    payload = dict(row.get("payload") or {})
    recorded: dict[str, str] = dict(payload.get("recorded_outcomes") or {})
    target_status = "ready" if succeeded else "failed"
    if outcome_key is not None:
        if recorded.get(outcome_key) == target_status:
            return await _enrich_schedule(conn, row)
        recorded[outcome_key] = target_status
        payload["recorded_outcomes"] = recorded
    if succeeded:
        payload["consecutive_failures"] = 0
        payload["paused_reason"] = None
        await execute(
            conn,
            "update schedules set payload=:p where id=:id",
            {"p": payload, "id": row["id"]},
        )
        return None
    failures = int(payload.get("consecutive_failures") or 0) + 1
    payload["consecutive_failures"] = failures
    enabled = int(row["enabled"])
    if failures >= threshold:
        enabled = 0
        reason_detail = f": {error}" if error else ""
        payload["paused_reason"] = (
            f"Paused automatically after {failures} consecutive failures{reason_detail}"
        )
    await execute(
        conn,
        "update schedules set enabled=:e, payload=:p where id=:id",
        {"e": enabled, "p": payload, "id": row["id"]},
    )
    updated = await one(conn, "select * from schedules where id=:id", {"id": row["id"]})
    return await _enrich_schedule(conn, updated) if updated else None
