"""Owner interventions on publisher documents. Always lock notebook before source rows."""

from typing import Literal

from glm.api.errors import APIError
from glm.db.sql import Connection, execute, one
from glm.store import audit, publish


async def hold_source(
    conn: Connection,
    source_id: str,
    reason: Literal["owner_modified", "owner_deleted"],
    actor: str = "system:source",
) -> None:
    await one(conn, "select id from notebook for update")
    row = await one(
        conn,
        """select p.id producer_id,p.name producer_name,d.id document_id,d.doc_key,
        d.revision,d.hold_reason,s.enabled from sources s
        join publish_documents d on d.source_id=s.id
        join publish_producers p on p.id=d.producer_id
        where s.id=:s for update of p.id,d.id,s.id""",
        {"s": source_id},
    )
    if row is None:
        return
    # A purge after a soft delete retains the original inclusion choice and hold.
    if row["hold_reason"] == "owner_deleted":
        return
    await execute(
        conn,
        """begin
          update publish_documents set hold_reason=:reason,replay_allowed=0,next_enabled=:enabled
          where id=:d;
          update jobs set state='cancelled',finished_at=systimestamp,locked_by=null,lease_until=null
          where state in ('queued','running') and id in
            (select job_id from source_ingest_requests where source_id=:s);
          update publish_receipts set state='cancelled',failure_code='cancelled'
          where document_id=:d and state='queued';
        end;""",
        {"reason": reason, "d": row["document_id"], "s": source_id, "enabled": row["enabled"]},
    )
    await publish.log(conn, {**row, "actor": actor}, "publish.hold", code=reason)


async def release(
    conn: Connection,
    name: str,
    key: str,
    expected: int,
    mode: Literal["resume", "recreate"],
    actor: str,
) -> None:
    await one(conn, "select id from notebook for update")
    row = await one(
        conn,
        """select p.id producer_id,p.name producer_name,d.id document_id,d.doc_key,
        d.revision,d.hold_reason,d.source_id,s.deleted_at
        from publish_producers p join publish_documents d on d.producer_id=p.id
        left join sources s on s.id=d.source_id
        where p.name=:name and d.doc_key=:key for update of p.id,d.id,s.id""",
        {"name": name, "key": key},
    )
    if row is None:
        raise KeyError(key)
    if row["revision"] != expected:
        raise APIError(409, "publish_version_conflict", "Publisher revision changed")
    live = row["source_id"] is not None and row["deleted_at"] is None
    if not row["hold_reason"] or (mode == "resume" and not live) or (mode == "recreate" and live):
        raise APIError(409, "publish_release_conflict", "Release mode does not match the hold")
    await execute(
        conn,
        """update publish_documents set hold_reason=null,replay_allowed=0,
        source_id=case when :release_mode='recreate' then null else source_id end where id=:d""",
        {"release_mode": mode, "d": row["document_id"]},
    )
    await publish.log(conn, {**row, "actor": actor}, "publish.release", code=mode)


async def revoke(conn: Connection, name: str, actor: str) -> None:
    await one(conn, "select id from notebook for update")
    value = await publish.producer(conn, name)
    await execute(
        conn,
        "update access_tokens set revoked_at=systimestamp "
        "where producer_id=:p and revoked_at is null",
        {"p": value["id"]},
    )
    await audit.append(
        conn,
        actor,
        "publish.revoke",
        target_kind="producer",
        target_id=value["id"],
        detail={"producer": name, "producer_id": value["id"]},
    )


async def linked(conn: Connection, source_id: str) -> bool:
    return (
        await one(
            conn,
            "select id from sources where id=:s and publisher_document_id is not null",
            {"s": source_id},
        )
        is not None
    )


async def lock_source(conn: Connection, source_id: str) -> None:
    await one(conn, "select id from notebook for update")
    await one(
        conn,
        """select p.id from sources s
        join publish_documents d on d.source_id=s.id
        join publish_producers p on p.id=d.producer_id
        where s.id=:s for update of p.id,d.id,s.id""",
        {"s": source_id},
    )


async def configure(
    conn: Connection,
    name: str,
    max_stored_bytes: int | None,
    actor: str,
    *,
    can_attest: bool | None = None,
) -> None:
    if max_stored_bytes is None and can_attest is None:
        raise ValueError("Supply at least one of max_stored_bytes or can_attest")
    if max_stored_bytes is not None and not 0 < max_stored_bytes <= 1048576 * 1024 * 1024:
        raise ValueError("Stored byte cap must be positive and at most 1048576 MiB")
    await one(conn, "select id from notebook for update")
    value = await publish.producer(conn, name)
    if max_stored_bytes is not None:
        await execute(
            conn,
            "update publish_producers set max_stored_bytes=:cap where id=:p",
            {"cap": max_stored_bytes, "p": value["id"]},
        )
        await audit.append(
            conn,
            actor,
            "publish.limits",
            target_kind="producer",
            target_id=value["id"],
            detail={
                "producer": name,
                "producer_id": value["id"],
                "max_stored_bytes": max_stored_bytes,
            },
        )
    if can_attest is not None and int(can_attest) != int(value["can_attest"]):
        await execute(
            conn,
            "update publish_producers set can_attest=:attest where id=:p",
            {"attest": int(can_attest), "p": value["id"]},
        )
        await audit.append(
            conn,
            actor,
            "publish.attest",
            target_kind="producer",
            target_id=value["id"],
            detail={
                "producer": name,
                "producer_id": value["id"],
                "can_attest": bool(can_attest),
            },
        )
