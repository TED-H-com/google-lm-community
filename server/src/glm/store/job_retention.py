"""Bounded, opt-in job history retention; preserve operational references.

Cancellation history is retained. A terminal job may still be an ingestion fence,
publisher receipt, artifact dependency or a recovery checkpoint. Never unlink those
records just to make their jobs eligible. JSON references are conservative substring
matches of ULIDs: a false match retains extra history, never deletes needed history.
"""

import re

from glm.db.sql import Connection, execute, one, rows
from glm.dto import JsonObject
from glm.store import audit

# A scheduled artifact keeps its dispatch ID in origin_key. A notification
# uses its job ID as its own ID and in notify:<job>:<binding>:<part> delivery
# keys. Pending deliveries can outlive the notification itself.
RELATIONAL = """
 ((j.state='succeeded' and j.finished_at<systimestamp-numtodsinterval(:success_days,'DAY'))
 or (j.state='failed' and j.finished_at<systimestamp-numtodsinterval(:failed_days,'DAY')))
 and j.locked_by is null and j.lease_until is null
 and not exists(select 1 from sources s where s.latest_ingest_job=j.id)
 and not exists(select 1 from source_ingest_requests r where r.job_id=j.id)
 and not exists(select 1 from schedules s where s.last_job_id=j.id)
 and not exists(select 1 from artifacts a where a.job_id=j.id)
 and not exists(select 1 from artifacts a where a.origin_key=j.id)
 and not exists(select 1 from publish_receipts r where r.job_id=j.id)
 and not exists(select 1 from learn_inbox i where i.job_id=j.id)
 and not exists(select 1 from learn_runs r where r.request_job_id=j.id)
 and not exists(select 1 from learn_checkpoints c where c.owner_id=j.id
   or instr(c.operation_key,j.id)>0)
 and not exists(select 1 from channel_inbox i where i.job_id=j.id)
 and not exists(select 1 from channel_bindings b where b.active_job=j.id)
 and not exists(select 1 from channel_notifications n where n.id=j.id)
 and not exists(select 1 from channel_deliveries d
   where d.delivery_key like 'notify:'||j.id||':%')
"""
JSON_REFERENCES = """
 and not exists(select 1 from embedding_sets e
   where dbms_lob.instr(json_serialize(e.params returning clob),j.id)>0)
 and not exists(select 1 from learn_checkpoints c
   where dbms_lob.instr(json_serialize(c.result returning clob),j.id)>0)
 and not exists(select 1 from schedules s
   where dbms_lob.instr(json_serialize(s.payload returning clob),j.id)>0)
 and not exists(select 1 from jobs p where p.id<>j.id and (
   dbms_lob.instr(json_serialize(p.payload returning clob),j.id)>0
   or dbms_lob.instr(json_serialize(p.progress returning clob),j.id)>0
   or dbms_lob.instr(json_serialize(p.result returning clob),j.id)>0))
"""
ELIGIBLE = RELATIONAL + JSON_REFERENCES

# Scan each document once rather than serializing every job for every candidate.
# Overlapping matches preserve the old conservative substring semantics.
ULID_IN_TEXT = re.compile(r"(?=([0-9A-HJKMNP-TV-Z]{26}))")
REFERENCE_SCAN = """
 select id owner_id,json_serialize(payload returning clob) a,
 json_serialize(progress returning clob) b,json_serialize(result returning clob) c from jobs
 union all
 select null,json_serialize(params returning clob),null,null from embedding_sets
 union all
 select null,json_serialize(result returning clob),null,null from learn_checkpoints
 union all
 select null,json_serialize(payload returning clob),null,null from schedules
"""


async def _referenced(conn: Connection) -> set[str]:
    found: set[str] = set()
    with conn.cursor() as cursor:
        cursor.arraysize = 8
        await cursor.execute(REFERENCE_SCAN)
        while batch := await cursor.fetchmany(8):
            for owner, *documents in batch:
                for document in documents:
                    for match in ULID_IN_TEXT.finditer(document or ""):
                        identity = match[1]
                        if identity != owner:
                            found.add(identity)
                        if len(found) > 100_000:
                            # Refuse before deletion; memory limits must never drop protection.
                            raise ValueError(
                                "Job retention reference budget exceeded; no jobs removed"
                            )
    return found


async def prune(
    conn: Connection,
    *,
    success_days: int = 30,
    failed_days: int = 90,
    limit: int = 50,
    apply: bool = False,
    actor: str = "system:retention",
) -> JsonObject:
    if (
        type(success_days) is not int
        or type(failed_days) is not int
        or not 1 <= success_days <= 36500
        or not 1 <= failed_days <= 36500
    ):
        raise ValueError("Retention days must be between 1 and 36500")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("Batch limit must be between 1 and 500")
    if apply:
        # Shared lock order with ingestion and restoration. Caller commits this
        # short batch; no model work, file transfer, or sleep occurs under it.
        await one(conn, "select id from notebook for update")
    binds = {"success_days": success_days, "failed_days": failed_days}
    references = await _referenced(conn)
    candidates: list[str] = []
    after = "0"
    while len(candidates) < limit:
        page = await rows(
            conn,
            f"""select j.id from jobs j where j.id>:after_id and {RELATIONAL}
            order by j.id fetch first 500 rows only""",
            {**binds, "after_id": after},
        )
        if not page:
            break
        candidates.extend(row["id"] for row in page if row["id"] not in references)
        after = page[-1]["id"]
    candidates = candidates[:limit]
    deleted = 0
    if apply:
        for candidate in candidates:
            # Recheck immediately before deletion; do not rely on the preview.
            deleted += await execute(
                conn,
                f"delete from jobs j where j.id=:job_id and {ELIGIBLE}",
                {**binds, "job_id": candidate},
            )
        if deleted:
            await audit.append(
                conn,
                actor,
                "jobs.prune",
                detail={**binds, "deleted": deleted},
            )
    return {
        **binds,
        "eligible_in_batch": len(candidates),
        "deleted": deleted,
        "applied": apply,
        "batch_limit": limit,
    }
