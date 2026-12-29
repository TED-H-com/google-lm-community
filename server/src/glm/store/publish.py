"""Notebook-local publisher identities and receipts. The caller owns transactions."""

import re
from dataclasses import dataclass
from typing import Any

from glm.api.errors import APIError
from glm.db import events
from glm.db.sql import Connection, error_code, execute, one, rows
from glm.dto import AccessToken, Job, JsonObject, Page, Source, VersionResult, new_id
from glm.ingest.publish_models import (
    CurrentStatus,
    DocumentStatus,
    Failure,
    FailureCode,
    Receipt,
    Status,
)
from glm.ingest.publish_settings import PublishSettings
from glm.store import audit

KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,199}$")


async def pending_job(conn: Connection, source_id: str) -> Job | None:
    """Caller holds the notebook/source lock until returning or enqueueing a replacement."""
    row = await one(
        conn,
        """select j.* from sources s
        join publish_documents d on d.id=s.publisher_document_id and d.source_id=s.id
        join publish_receipts r on r.document_id=d.id and r.revision=d.revision
        join jobs j on j.id=r.job_id and j.id=s.latest_ingest_job
        where s.id=:source_id and s.deleted_at is null and d.hold_reason is null
        and r.state='queued' and j.state in ('queued','running')""",
        {"source_id": source_id},
    )
    return Job.model_validate(row) if row else None


async def producer(conn: Connection, name: str, *, create: bool = False) -> dict[str, Any]:
    row = await one(conn, "select * from publish_producers where name=:name", {"name": name})
    if row is None and create:
        ident = new_id()
        try:
            await execute(
                conn,
                "insert into publish_producers(id,name,max_stored_bytes) values(:id,:name,:cap)",
                {"id": ident, "name": name, "cap": PublishSettings().stored_bytes},
            )
        except Exception as exc:
            if error_code(exc) != 1:
                raise
        row = await one(conn, "select * from publish_producers where name=:name", {"name": name})
    if row is None:
        raise KeyError(name)
    return row


async def producer_info(conn: Connection, producer_id: str | None) -> dict[str, Any]:
    if producer_id is None:
        raise KeyError("producer")
    row = await one(
        conn,
        """select name,can_attest,
        (select restore_id from archive_fence where singleton=1) restore_id
        from publish_producers where id=:id""",
        {"id": producer_id},
    )
    if row is None:
        raise KeyError(producer_id)
    return {
        "name": row["name"],
        "can_attest": bool(row["can_attest"]),
        "restore_id": row["restore_id"],
    }


@dataclass(frozen=True)
class Outcome:
    status: int
    body: JsonObject


def acknowledgement(row: dict[str, Any]) -> Outcome:
    return Outcome(
        202 if row["operation"] == "put" else 200,
        Receipt(
            receipt=row["receipt_id"],
            version=row["revision"],
            content_sha256=row.get("content_sha256"),
            chars=row.get("char_count"),
        ).model_dump(),
    )


def state(row: dict[str, Any]) -> str:
    if row.get("hold_reason"):
        return "blocked"
    if row["state"] != "queued":
        return row["state"]
    if row.get("job_state") in {"failed", "cancelled"}:
        return row["job_state"]
    if row.get("job_state") not in {"queued", "running"}:
        return "cancelled"
    if row.get("latest_ingest_job") != row.get("job_id"):
        return "cancelled"
    return "processing" if row["job_state"] == "running" else "queued"


async def lock(conn: Connection, token: AccessToken, doc_key: str) -> dict[str, Any]:
    # The notebook lock serializes absent keys and matches ingestion/delete lock ordering.
    await one(conn, "select id from notebook for update")
    row = await one(
        conn,
        """select p.id producer_id,p.name producer_name,p.max_stored_bytes,p.can_attest,
        d.id document_id,d.revision,d.source_id current_source_id,d.hold_reason,
        d.replay_allowed,d.next_enabled,s.kind source_kind,s.provenance source_provenance,
        s.enabled source_enabled,s.deleted_at source_deleted,s.latest_ingest_job,
        r.id receipt_id,r.operation,r.fingerprint,r.state,r.failure_code,r.job_id,
        j.state job_state,v.content_sha256,v.char_count
        from publish_producers p
        left join publish_documents d on d.producer_id=p.id and d.doc_key=:key
        left join sources s on s.id=d.source_id
        left join publish_receipts r on r.document_id=d.id and r.revision=d.revision
        left join jobs j on j.id=r.job_id
        left join source_versions v on v.source_id=r.source_id and v.version=r.evidence_version
        where p.id=:producer and exists (
          select 1 from access_tokens t where t.id=:token and t.producer_id=p.id
          and t.revoked_at is null and (t.expires_at is null or t.expires_at>systimestamp))
        for update of p.id,d.id,s.id""",
        {"producer": token.producer_id, "key": doc_key, "token": token.id},
    )
    if row is None:
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    return {
        **row,
        "doc_key": doc_key,
        "actor": f"token:{token.id}",
        "revision": int(row["revision"] or 0),
    }


async def log(
    conn: Connection, row: dict[str, Any], action: str, *, code: str | None = None
) -> None:
    detail = {
        "producer": row["producer_name"],
        "producer_id": row["producer_id"],
        "doc_key": row["doc_key"],
        "version": row["revision"],
    }
    if row.get("receipt_id"):
        detail["receipt"] = row["receipt_id"]
    if code:
        detail["code"] = code
    await audit.append(
        conn,
        row["actor"],
        action,
        target_kind="publisher_document",
        target_id=row.get("document_id"),
        detail=detail,
    )


async def conflict(conn: Connection, row: dict[str, Any], code: str) -> Outcome:
    await log(conn, row, "publish.conflict", code=code)
    return Outcome(
        409,
        {
            "type": "about:blank",
            "title": "Publish conflict",
            "status": 409,
            "code": code,
            "current_version": row["revision"] or None,
        },
    )


async def decide(
    conn: Connection,
    row: dict[str, Any],
    expected: int | None,
    fingerprint: str,
    declaration: JsonObject,
    *,
    fence: bool = False,
) -> Outcome | None:
    if declaration.get("approved") and declaration.get("provenance") != "derived":
        await log(conn, row, "publish.reject", code="publish_approval_invalid")
        return Outcome(
            422,
            {
                "type": "about:blank",
                "title": "Invalid publish request",
                "status": 422,
                "code": "publish_approval_invalid",
            },
        )
    if declaration.get("approved") and not row["can_attest"]:
        await log(conn, row, "publish.reject", code="publish_attestation_forbidden")
        return Outcome(
            403,
            {
                "type": "about:blank",
                "title": "Forbidden",
                "status": 403,
                "code": "publish_attestation_forbidden",
            },
        )
    if row["hold_reason"]:
        return await conflict(conn, row, "publish_" + row["hold_reason"])
    revision = row["revision"]
    same = row["operation"] == "put" and row["fingerprint"] == fingerprint and row["replay_allowed"]
    behind = (expected or 0) == revision - 1
    current_ready = expected == revision and state(row) == "ready"
    # fence removes only the replay of the current ready revision.
    if same and (behind or (current_ready and not fence)):
        await log(conn, row, "publish.replay")
        return acknowledgement(row)
    if (expected or 0) != revision:
        return await conflict(conn, row, "publish_version_conflict")
    if row.get("receipt_id") and state(row) in {"queued", "processing"}:
        return await conflict(conn, row, "publish_in_progress")
    if (
        row["current_source_id"]
        and row["source_deleted"] is None
        and (
            row["source_kind"] != declaration["kind"]
            or row["source_provenance"] != declaration["provenance"]
        )
    ):
        return await conflict(conn, row, "publish_identity_conflict")
    return None


async def accept(
    conn: Connection,
    row: dict[str, Any],
    declaration: JsonObject,
    fingerprint: str,
    raw_sha256: str,
) -> Outcome:
    from glm.store import ingestion

    document_id = row["document_id"] or new_id()
    new_source = not row["current_source_id"] or row["source_deleted"] is not None
    source_id = new_id() if new_source else row["current_source_id"]
    receipt_id, job_id = new_id(), new_id()
    revision = row["revision"] + 1
    enabled = row["next_enabled"] if new_source else row["source_enabled"]
    enabled = 1 if enabled is None else int(enabled)
    payload = {
        "source_id": source_id,
        "raw_sha256": raw_sha256,
        "media_type": declaration["media_type"],
        "reason": "create" if new_source else "update",
    }
    detail = {
        "producer": row["producer_name"],
        "producer_id": row["producer_id"],
        "doc_key": row["doc_key"],
        "receipt": receipt_id,
        "version": revision,
    }
    # A single round trip for the existing queue seam and its receipt/audit.
    # No independent extraction, hidden dedupe source lookup, or extra job kind.
    await execute(
        conn,
        f"""
    begin
      if :new_document=1 then
        insert into publish_documents(id,producer_id,doc_key)
        values(:document_id,:producer_id,:doc_key);
      end if;
      if :new_source=1 then
        insert into sources(id,kind,provenance,title,media_type,origin_uri,metadata,
                            created_by,publisher_document_id,enabled)
        values(:source_id,:kind,:provenance,:title,:media,:origin,:metadata,
               :actor,:document_id,:enabled);
      end if;
      update jobs set state='cancelled',finished_at=systimestamp,locked_by=null,lease_until=null
        where state in ('queued','running')
        and id in (select job_id from source_ingest_requests where source_id=:source_id);
      insert into jobs(id,kind,payload,dedupe_key,created_by)
        values(:job_id,'source.ingest',:payload,:dedupe,:actor);
      insert into source_ingest_requests(job_id,source_id,raw_sha256)
        values(:job_id,:source_id,:raw);
      update sources set latest_ingest_job=:job_id,status='pending',status_detail=null,
        updated_at=systimestamp where id=:source_id;
      {ingestion.MAINTAIN_SCHEDULE_SQL};
      insert into publish_receipts(id,document_id,revision,operation,fingerprint,declaration,
                                   job_id,source_id)
        values(:receipt_id,:document_id,:revision,'put',:fingerprint,:declaration,:job_id,:source_id);
      update publish_documents set revision=:revision,source_id=:source_id,
        next_enabled=:enabled,replay_allowed=1 where id=:document_id;
      insert into audit_log(id,actor,action,target_kind,target_id,detail)
        values(:audit_id,:actor,'publish.accept','publisher_document',:document_id,:detail);
    end;""",
        {
            **ingestion.maintain_schedule_binds(),
            "new_document": int(not row["document_id"]),
            "new_source": int(new_source),
            "document_id": document_id,
            "producer_id": row["producer_id"],
            "doc_key": row["doc_key"],
            "source_id": source_id,
            "kind": declaration["kind"],
            "provenance": declaration["provenance"],
            "title": declaration["title"],
            "media": declaration["media_type"],
            "origin": declaration["origin_url"],
            "metadata": {
                "title_origin": "given",
                "producer_metadata": declaration["producer_metadata"],
            },
            "actor": row["actor"],
            "enabled": enabled,
            "job_id": job_id,
            "payload": payload,
            "dedupe": f"source.ingest:{source_id}:{raw_sha256}",
            "raw": raw_sha256,
            "receipt_id": receipt_id,
            "revision": revision,
            "fingerprint": fingerprint,
            "declaration": declaration,
            "audit_id": new_id(),
            "detail": detail,
        },
    )
    events.queued(conn)
    return acknowledgement({"operation": "put", "receipt_id": receipt_id, "revision": revision})


async def create_fence(conn: Connection, row: dict[str, Any]) -> Outcome:
    """The missing request for a key that has no document: a retraction at revision 1."""
    document_id, receipt_id = new_id(), new_id()
    await execute(
        conn,
        """
    begin
      insert into publish_documents(
        id,producer_id,doc_key,revision,source_id,replay_allowed,next_enabled)
      values(:id,:producer,:doc_key,1,null,0,1);
      insert into publish_receipts(id,document_id,revision,operation,state)
      values(:receipt,:id,1,'retract','retracted');
    end;""",
        {
            "id": document_id,
            "producer": row["producer_id"],
            "doc_key": row["doc_key"],
            "receipt": receipt_id,
        },
    )
    await log(
        conn,
        {**row, "document_id": document_id, "receipt_id": receipt_id, "revision": 1},
        "publish.retract",
    )
    return acknowledgement({"operation": "retract", "receipt_id": receipt_id, "revision": 1})


async def retract(
    conn: Connection, row: dict[str, Any], expected: int, *, fence: bool = False
) -> Outcome:
    if row["hold_reason"]:
        return await conflict(conn, row, "publish_" + row["hold_reason"])
    if row["document_id"] is None:
        if expected == 0:
            return await create_fence(conn, row)
        raise APIError(404, "not_found", "Publisher submission not found")
    behind = expected == row["revision"] - 1
    current = expected == row["revision"]
    if row["operation"] == "retract" and (behind or (current and not fence)):
        await log(conn, row, "publish.replay")
        return acknowledgement(row)
    if expected != row["revision"]:
        return await conflict(conn, row, "publish_version_conflict")
    from glm.store import ingestion

    if row["current_source_id"] and row["source_deleted"] is None:
        await ingestion.delete(conn, row["current_source_id"], False, publisher=True)
    receipt_id, revision = new_id(), row["revision"] + 1
    await execute(
        conn,
        """
    begin
      update publish_receipts set state='cancelled',failure_code='cancelled'
      where document_id=:doc and state='queued';
      insert into publish_receipts(id,document_id,revision,operation,state,source_id)
      values(:id,:doc,:revision,'retract','retracted',:source_id);
      update publish_documents set revision=:revision,source_id=null,next_enabled=:enabled,
      replay_allowed=0 where id=:doc;
    end;""",
        {
            "id": receipt_id,
            "doc": row["document_id"],
            "revision": revision,
            "source_id": row["current_source_id"],
            "enabled": row["source_enabled"]
            if row["source_enabled"] is not None
            else row["next_enabled"],
        },
    )
    await log(conn, {**row, "receipt_id": receipt_id, "revision": revision}, "publish.retract")
    return acknowledgement({"operation": "retract", "receipt_id": receipt_id, "revision": revision})


def _status_fields(row: dict[str, Any]) -> dict[str, Any]:
    value = state(row)
    code = (
        row["hold_reason"]
        if value == "blocked"
        else "cancelled"
        if value == "cancelled"
        else (row["failure_code"] or "processing_failed")
        if value == "failed"
        else None
    )
    owner_changed = (
        True
        if (
            row["revision"] == row["doc_revision"]
            and row["operation"] == "put"
            and (row["hold_reason"] is not None or int(row["replay_allowed"] or 0) == 0)
        )
        else None
    )
    return {
        "receipt": row["receipt_id"],
        "version": row["revision"],
        "state": value,
        "failure": Failure(code=code) if code else None,
        "owner_changed": owner_changed,
        "content_sha256": row["content_sha256"],
        "chars": row["char_count"],
    }


async def status(
    conn: Connection,
    producer_id: str | None,
    *,
    doc_key: str | None = None,
    receipt: str | None = None,
) -> Status:
    row = await one(
        conn,
        """
    select r.id receipt_id,r.revision,r.operation,r.state,r.failure_code,r.job_id,
           j.state job_state,d.revision doc_revision,d.hold_reason,d.replay_allowed,
           s.latest_ingest_job,v.content_sha256,v.char_count,
           case when s.id=d.source_id and s.deleted_at is null
                     and s.approved_version=s.current_version then 1 else 0 end approved
    from publish_documents d join publish_receipts r on r.document_id=d.id
    left join jobs j on j.id=r.job_id left join sources s on s.id=r.source_id
    left join source_versions v on v.source_id=r.source_id and v.version=r.evidence_version
    where d.producer_id=:producer and
      ((:receipt is not null and r.id=:receipt)
       or (:receipt is null and d.doc_key=:key and r.revision=d.revision))""",
        {"producer": producer_id, "receipt": receipt, "key": doc_key},
    )
    if row is None:
        raise APIError(404, "not_found", "Publisher submission not found")
    fields = _status_fields(row)
    if receipt is None:
        return CurrentStatus(approved=bool(row["approved"]), **fields)
    return Status.model_validate(fields)


async def list_documents(
    conn: Connection,
    producer_id: str | None,
    *,
    limit: int = 100,
    cursor: str | None = None,
) -> Page[DocumentStatus]:
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    if cursor is not None and not KEY_PATTERN.fullmatch(cursor):
        raise ValueError("cursor must be a document key returned as next_cursor")
    result = await rows(
        conn,
        """
    select d.doc_key,r.id receipt_id,r.revision,r.operation,r.state,r.failure_code,
           r.job_id,j.state job_state,d.revision doc_revision,d.hold_reason,
           d.replay_allowed,s.latest_ingest_job,v.content_sha256,v.char_count,
           case when s.id=d.source_id and s.deleted_at is null
                     and s.approved_version=s.current_version then 1 else 0 end approved
    from publish_documents d join publish_receipts r on r.document_id=d.id and r.revision=d.revision
    left join jobs j on j.id=r.job_id left join sources s on s.id=r.source_id
    left join source_versions v on v.source_id=r.source_id and v.version=r.evidence_version
    where d.producer_id=:producer and (:after is null or d.doc_key>:after)
    order by d.doc_key fetch first :page_limit rows only""",
        {"producer": producer_id, "after": cursor, "page_limit": limit + 1},
    )
    items = [
        DocumentStatus(doc_key=r["doc_key"], approved=bool(r["approved"]), **_status_fields(r))
        for r in result[:limit]
    ]
    return Page(items=items, next_cursor=items[-1].doc_key if len(result) > limit else None)


async def worker_receipt(conn: Connection, job: Job) -> dict[str, Any] | None:
    return await one(conn, "select * from publish_receipts where job_id=:j", {"j": job.id})


def overlay(source: Source, receipt: dict[str, Any]) -> Source:
    value = receipt["declaration"]
    return source.model_copy(
        update={
            "title": value["title"],
            "origin_uri": value["origin_url"],
            "media_type": value["media_type"],
            "metadata": {
                **source.metadata,
                "title_origin": "given",
                "producer_metadata": value["producer_metadata"],
            },
        }
    )


async def applied(
    conn: Connection,
    job: Job,
    result: VersionResult,
    *,
    previous: Source | None = None,
) -> None:
    from glm.store import sources

    row = await one(
        conn,
        """select r.id receipt_id, r.revision, r.declaration, r.source_id,
                  d.id document_id, d.doc_key,
                  p.id producer_id, p.name producer_name, p.can_attest,
                  coalesce(j.created_by, 'system:ingest') actor
           from publish_receipts r
           join publish_documents d on d.id = r.document_id
           join publish_producers p on p.id = d.producer_id
           join jobs j on j.id = r.job_id
           where r.job_id = :j and r.state = 'queued'
           for update of r.id""",
        {"j": job.id},
    )
    if row is None:
        return
    await execute(
        conn,
        """
    begin
      update publish_receipts set state='ready',failure_code=null,evidence_version=:v
      where id=:r;
      insert into audit_log(id,actor,action,target_kind,target_id,detail)
      values(:id,:actor,'publish.version','publisher_document',:doc,:detail);
    end;""",
        {
            "v": result.version,
            "r": row["receipt_id"],
            "id": new_id(),
            "actor": row["actor"],
            "doc": row["document_id"],
            "detail": {
                "producer": row["producer_name"],
                "producer_id": row["producer_id"],
                "doc_key": row["doc_key"],
                "receipt": row["receipt_id"],
                "version": row["revision"],
            },
        },
    )
    if previous is None or previous.provenance != "derived":
        return
    v = result.version
    declaration = row["declaration"] or {}
    declared_approved = bool(declaration.get("approved"))
    can_attest = bool(row["can_attest"])
    producer_name = row["producer_name"]
    producer_actor = f"producer:{producer_name}"
    if declared_approved and not can_attest:
        await audit.append(
            conn,
            row["actor"],
            "publish.attestation_revoked",
            target_kind="publisher_document",
            target_id=row["document_id"],
            detail={
                "producer": producer_name,
                "producer_id": row["producer_id"],
                "doc_key": row["doc_key"],
                "receipt": row["receipt_id"],
                "version": row["revision"],
            },
        )
    attests = declared_approved and can_attest
    was_approved = previous.approved
    prev_ver = previous.approved_version
    prev_via = previous.approved_via
    if attests:
        if was_approved and prev_ver == v:
            return
        await sources.set_approval(conn, row["source_id"], v, producer_actor, "producer")
        await audit.append(
            conn,
            producer_actor,
            "source.approve",
            target_kind="source",
            target_id=row["source_id"],
            detail={
                "version": v,
                "via": "producer",
                "producer": producer_name,
                "doc_key": row["doc_key"],
                "receipt": row["receipt_id"],
            },
        )
    else:
        if was_approved and not (prev_via == "owner" and prev_ver == v):
            if prev_ver == v:
                await sources.clear_approval(conn, row["source_id"])
            await audit.append(
                conn,
                producer_actor,
                "source.unapprove",
                target_kind="source",
                target_id=row["source_id"],
                detail={
                    "version": prev_ver,
                    "via": prev_via,
                    "producer": producer_name,
                    "doc_key": row["doc_key"],
                    "receipt": row["receipt_id"],
                },
            )


async def failed_attempt(conn: Connection, job: Job, code: FailureCode) -> None:
    await execute(
        conn,
        """
    update publish_receipts set failure_code=:code where job_id=:j and state='queued'
    """,
        {"j": job.id, "code": code},
    )


async def reconcile(conn: Connection, job_id: str | None = None) -> None:
    # Also handles restore cancellation and worker lease exhaustion, without error-text parsing.
    await execute(
        conn,
        """
    begin
      update publish_receipts r set
        state=case when exists(select 1 from jobs j where j.id=r.job_id and j.state='failed')
                   then 'failed' else 'cancelled' end,
        failure_code=coalesce(r.failure_code,'processing_failed')
      where r.state='queued' and (:j is null or r.job_id=:j)
        and not exists(select 1 from jobs j where j.id=r.job_id
          and j.state in ('queued','running'));
      update sources s set status='ready',status_detail=null
      where s.deleted_at is null and s.current_version is not null
        and (s.status<>'ready' or s.status_detail is not null)
        and exists(select 1 from publish_receipts r where r.source_id=s.id
          and r.job_id=s.latest_ingest_job and r.state in ('failed','cancelled')
          and (:j is null or r.job_id=:j));
    end;""",
        {"j": job_id},
    )


async def rejected(
    conn: Connection,
    token: AccessToken,
    doc_key: str,
    code: str,
) -> None:
    await log(
        conn,
        {
            "producer_name": token.producer,
            "producer_id": token.producer_id,
            "doc_key": doc_key,
            "actor": f"token:{token.id}",
            "revision": None,
        },
        "publish.reject",
        code=code,
    )


async def admission(conn: Connection, row: dict[str, Any], size: int) -> Outcome | None:
    usage = await one(
        conn,
        """with own_sources as (
          select s.id from sources s join publish_documents d on d.id=s.publisher_document_id
          where d.producer_id=:p
        ), raw_refs as (
          select v.source_id,v.raw_sha256 sha from source_versions v
          join own_sources s on s.id=v.source_id where v.raw_sha256 is not null
          union select r.source_id,r.raw_sha256 from source_ingest_requests r
          join own_sources s on s.id=r.source_id where r.raw_sha256 is not null
        )
        select
          (select coalesce(sum(b.byte_size),0) from raw_refs r join blobs b on b.sha256=r.sha)
          + (select coalesce(sum(v.char_count*4),0) from source_versions v
             join own_sources s on s.id=v.source_id)
          + (select coalesce(sum((c.char_end-c.char_start)*4+8192),0) from chunks c
             join own_sources s on s.id=c.source_id)
          + (select count(*)*16384 from publish_receipts r
             join publish_documents d on d.id=r.document_id where d.producer_id=:p)
          + (select count(*)*4096 from own_sources) stored_bytes,
          (select count(*) from publish_receipts r
             join publish_documents d on d.id=r.document_id
             join jobs j on j.id=r.job_id join sources s on s.id=r.source_id
             where d.producer_id=:p and d.revision=r.revision and d.hold_reason is null
               and r.state='queued' and j.state in ('queued','running')
               and s.latest_ingest_job=r.job_id) pending
        from dual""",
        {"p": row["producer_id"]},
    )
    assert usage is not None
    code = (
        "publish_pending_limit"
        if usage["pending"] >= PublishSettings().max_pending
        else "publish_storage_limit"
        if usage["stored_bytes"] + size + 20480 > row["max_stored_bytes"]
        else None
    )
    if code is None:
        return None
    await log(conn, row, "publish.reject", code=code)
    return Outcome(
        429,
        {
            "type": "about:blank",
            "title": "Publisher limit reached",
            "status": 429,
            "code": code,
        },
    )
