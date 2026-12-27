"""Diagnostic queries: aggregate metadata only, never payloads or credentials."""

from typing import Any

from glm.db.sql import Connection, execute, one, rows


async def heartbeat(conn: Connection, worker: str) -> None:
    # The predicate also bounds writes across multiple worker processes.
    await execute(
        conn,
        """update ops_worker set seen_at=systimestamp,worker_id=:worker
        where singleton=1 and (seen_at is null or seen_at<systimestamp-interval '1' minute)""",
        {"worker": worker},
    )


async def schema(conn: Connection) -> list[dict[str, Any]]:
    return await rows(conn, "select version,name,checksum from schema_migrations order by version")


async def storage(conn: Connection) -> int:
    row = await one(conn, "select nvl(sum(bytes),0) n from user_segments")
    return int(row["n"]) if row else 0


async def tablespace_quota(conn: Connection) -> int | None:
    """Bytes the user may allocate in the default tablespace.

    None means unlimited: ``UNLIMITED TABLESPACE`` is enabled, or the quota row
    has ``max_bytes < 0``. Callers bound that by the configured database size.
    A row with ``max_bytes >= 0`` is that cap. No row and no privilege is 0.
    A failure to read either view propagates; it is not reported as zero.
    """
    # The privilege overrides a quota row, and a missing row is zero only without it.
    privilege = await one(
        conn,
        "select privilege from session_privs where privilege='UNLIMITED TABLESPACE'",
    )
    if privilege is not None:
        return None
    row = await one(
        conn,
        """select max_bytes from user_ts_quotas
        where tablespace_name=(select default_tablespace from user_users)""",
    )
    if row is None or row.get("max_bytes") is None:
        return 0
    value = int(row["max_bytes"])
    return None if value < 0 else value


async def indexes(conn: Connection) -> dict[str, Any]:
    row = await one(
        conn,
        """select
        (select count(*) from user_indexes where index_name='CHUNKS_TEXT_IDX'
          and status='VALID' and domidx_status='VALID' and domidx_opstatus='VALID') valid,
        (select count(*) from ctx_user_pending) pending,
        (select count(*) from ctx_user_index_errors
          where err_timestamp>sysdate-1) errors from dual""",
    )
    return row or {}


async def sessions(conn: Connection) -> int:
    # Readable without extra grants, but counts only this notebook user's sessions.
    # Other users are invisible here; Always Free's 30-session limit counts them too.
    row = await one(conn, "select count(*) n from v$rsrc_session_info")
    return int(row["n"]) if row else 0


async def work(conn: Connection) -> dict[str, Any]:
    row = await one(
        conn,
        """select
        (select max(seen_at) from ops_worker) worker_seen,
        (select count(*) from jobs where state='queued' and run_after<=systimestamp) waiting,
        (select min(created_at) from jobs where state='queued'
          and run_after<=systimestamp) oldest,
        (select count(*) from jobs where state='running'
          and (lease_until<systimestamp or lease_until is null)) expired,
        (select count(*) from schedules where enabled=1
          and next_run_at<systimestamp-interval '5' minute) overdue,
        (select count(*) from messages where status='streaming'
          and created_at<systimestamp-interval '10' minute) streaming,
        systimestamp db_time from dual""",
    )
    failed = await rows(
        conn,
        """select kind,count(*) n from jobs where state='failed'
        and finished_at>systimestamp-interval '1' day group by kind order by kind""",
    )
    return {**(row or {}), "failed": {r["kind"]: int(r["n"]) for r in failed}}


async def channel_bindings(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select id,account,channel,chat_id,trim(chat_title) chat_title
        from channel_bindings where revoked_at is null order by account,chat_id,id""",
    )
