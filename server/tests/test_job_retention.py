"""Real Oracle coverage of deletion boundaries and retained workflow references."""

import pytest

from glm.db.sql import Connection, execute, one
from glm.dto import ScheduleSpec
from glm.store import job_retention, jobs, schedules


async def finished(conn: Connection, state: str, days: int) -> str:
    job = await jobs.enqueue(conn, "noop")
    await execute(
        conn,
        """update jobs set state=:state,
        finished_at=systimestamp-numtodsinterval(:days,'DAY') where id=:id""",
        {"id": job.id, "state": state, "days": days},
    )
    return job.id


async def test_retention_preview_cutoffs_and_audit(conn: Connection) -> None:
    expired = {await finished(conn, "succeeded", 31), await finished(conn, "failed", 91)}
    kept = {
        await finished(conn, "succeeded", 29),
        await finished(conn, "failed", 89),
        await finished(conn, "cancelled", 200),
        (await jobs.enqueue(conn, "noop")).id,
    }
    preview = await job_retention.prune(conn)
    assert preview["eligible_in_batch"] == 2 and preview["deleted"] == 0
    for identity in expired | kept:
        assert await jobs.get(conn, identity) is not None
    result = await job_retention.prune(conn, apply=True)
    assert result["deleted"] == 2
    for identity in expired:
        assert await jobs.get(conn, identity) is None
    for identity in kept:
        assert await jobs.get(conn, identity) is not None
    record = await one(conn, "select detail from audit_log where action='jobs.prune'")
    assert record and record["detail"]["deleted"] == 2
    assert (await job_retention.prune(conn, apply=True))["deleted"] == 0


async def test_retention_preserves_fk_and_json_recovery_dependencies(conn: Connection) -> None:
    scheduled = await finished(conn, "succeeded", 100)
    schedule = await schedules.upsert(conn, "preserved", "noop", ScheduleSpec(interval_seconds=60))
    await schedules.mark_run(conn, schedule, scheduled)
    child = await finished(conn, "failed", 100)
    parent = await jobs.enqueue(conn, "noop", {"nested": {"children": [child]}})
    await execute(
        conn,
        "update jobs set state='failed',finished_at=systimestamp-numtodsinterval(100,'DAY') "
        "where id=:id",
        {"id": parent.id},
    )
    checkpoint = await finished(conn, "succeeded", 100)
    await execute(
        conn,
        """insert into learn_checkpoints(owner_id,operation_key,result)
        values(:id,'retention',:value)""",
        {"id": parent.id, "value": {"job_id": checkpoint}},
    )
    unreferenced = await finished(conn, "succeeded", 100)
    assert (await job_retention.prune(conn, apply=True))["deleted"] == 1
    assert await jobs.get(conn, unreferenced) is None
    for identity in (scheduled, child, checkpoint, parent.id):
        assert await jobs.get(conn, identity) is not None


async def test_retention_batches_and_newest_cursor(conn: Connection) -> None:
    identities = sorted([await finished(conn, "succeeded", 100) for _ in range(5)])
    page = await jobs.list_jobs(conn, newest_first=True, limit=2)
    assert [job.id for job in page.items] == list(reversed(identities[-2:]))
    second = await jobs.list_jobs(conn, newest_first=True, limit=2, cursor=page.next_cursor)
    assert [job.id for job in second.items] == list(reversed(identities[1:3]))
    oldest = await jobs.list_jobs(conn, limit=2)
    assert [job.id for job in oldest.items] == identities[:2]
    assert (await job_retention.prune(conn, apply=True, limit=2))["deleted"] == 2
    assert (await job_retention.prune(conn))["eligible_in_batch"] == 3


async def test_retention_rejects_boolean_cutoffs(conn: Connection) -> None:
    with pytest.raises(ValueError, match="Retention days"):
        await job_retention.prune(conn, success_days=True, apply=True)
    with pytest.raises(ValueError, match="Batch limit"):
        await job_retention.prune(conn, limit=True, apply=True)


async def test_retention_at_production_history_size(conn: Connection) -> None:
    """A bounded batch must also work with a realistic retained job history."""
    import time

    await execute(
        conn,
        """insert into jobs(id,kind,state,payload,finished_at)
        select lpad(to_char(level),26,'0'),'noop','succeeded',json('{}'),
        systimestamp-numtodsinterval(40,'DAY') from dual connect by level<=12000""",
    )
    # More than one candidate page is protected by JSON references. Cleanup must
    # move past it without deleting those references or stalling on the first page.
    await jobs.enqueue(conn, "noop", {"children": [str(i).zfill(26) for i in range(1, 751)]})
    started = time.monotonic()
    result = await job_retention.prune(conn, apply=True, limit=50)
    elapsed = time.monotonic() - started
    assert result["deleted"] == 50
    remaining = await one(conn, "select count(*) n from jobs")
    assert remaining and remaining["n"] == 11951
    protected = await one(
        conn, "select count(*) n from jobs where id<=:last_id", {"last_id": str(750).zfill(26)}
    )
    assert protected and protected["n"] == 750
    print(f"retention 12000 rows / 50 deletions: {elapsed:.3f}s")
