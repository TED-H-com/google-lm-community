"""Terminal rebuilds release inactive vector tables, including after a crash."""

from datetime import timedelta

import pytest
from answer_data import seed
from conftest import Sandbox

from glm.db.sql import execute, identifier, one, transaction
from glm.dto import new_id, now
from glm.embed import FakeEmbedder
from glm.jobs.context import JobContext
from glm.jobs.handlers.reembed import reembed
from glm.jobs.worker import Worker
from glm.store import jobs, learn_content, vectors


@pytest.mark.parametrize("ending", ["failed", "cancelled", "expired"])
async def test_terminal_reembed_targets_are_reclaimed(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    monkeypatch.setenv("GLM_EMBEDDING_BATCH_SIZE", "2")
    await seed(
        db.registry,
        db.slug,
        [(f"Evidence {i}", f"Original passage number {i}.") for i in range(5)],
    )
    async with db.connection() as conn, transaction(conn):
        old = await vectors.active(conn)
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"}, max_attempts=1)
        job = await jobs.claim(conn, "interrupted-reembed", 120, kinds={"notebook.reembed"})
    assert job is not None
    db.registry.settings.lease_seconds = 120
    original = FakeEmbedder.embed_documents
    calls = 0

    async def interrupt_second_batch(self: FakeEmbedder, texts: list[str]):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted after the first batch")
        return await original(self, texts)

    monkeypatch.setattr(FakeEmbedder, "embed_documents", interrupt_second_batch)
    with pytest.raises(RuntimeError, match="interrupted after the first batch"):
        await reembed(JobContext(db.registry, db.slug, job), job.payload)
    async with db.connection() as conn, transaction(conn):
        target = next(
            s for s in await vectors.list_sets(conn) if s.params.get("reembed_job") == job.id
        )
        count = await one(conn, f"select count(*) n from {identifier(target.table_name)}")
        assert count is not None and count["n"] == 2
        if ending == "failed":
            await jobs.fail(conn, job, "permanent failure")
        elif ending == "cancelled":
            await jobs.cancel(conn, job.id)
        else:
            await execute(
                conn,
                "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
                {"id": job.id},
            )
    worker = Worker(db.registry)
    try:
        await worker.tick()
        await worker.drain()
        await worker.tick()
        await worker.drain()
    finally:
        worker.stop()
        await worker.drain()
    async with db.connection() as conn:
        ended = await jobs.get(conn, job.id)
        assert ended is not None and ended.state == (
            "cancelled" if ending == "cancelled" else "failed"
        )
        assert (await vectors.active(conn)).id == old.id
        assert all(item.id != target.id for item in await vectors.list_sets(conn))
        assert not await one(
            conn,
            "select table_name from user_tables where table_name=:name",
            {"name": target.table_name},
        )


async def test_cleanup_keeps_resumable_and_active_targets(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(
            conn, "notebook.reembed", {"embedding": "fake"}, run_after=now() + timedelta(days=1)
        )
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        running = await jobs.claim(conn, "running-reembed", 120, kinds={"notebook.reembed"})
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        succeeded = await jobs.claim(conn, "completed-reembed", 120, kinds={"notebook.reembed"})
        assert running is not None and succeeded is not None
        await jobs.complete(conn, succeeded)
        cancelled = await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        active_job = await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
    async with db.connection() as conn:
        old = await vectors.active(conn)
        pending = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": queued.id, "previous_set": old.id},
        )
        in_progress = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": running.id, "previous_set": old.id},
        )
        completed = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": succeeded.id, "previous_set": old.id},
        )
        orphan = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": cancelled.id, "previous_set": old.id},
        )
        active = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": active_job.id, "previous_set": old.id},
        )
        async with transaction(conn):
            await vectors.switch_active(conn, active.id)
            await jobs.cancel(conn, cancelled.id)
            await jobs.cancel(conn, active_job.id)
    worker = Worker(db.registry)
    try:
        await worker.tick()
        await worker.drain()
    finally:
        worker.stop()
        await worker.drain()
    async with db.connection() as conn:
        ids = {item.id for item in await vectors.list_sets(conn)}
        assert {pending.id, in_progress.id, active.id} <= ids
        assert orphan.id not in ids and completed.id not in ids
        assert (await vectors.active(conn)).id == active.id


async def test_cleanup_waits_for_a_resumable_successor(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        predecessor_job = await jobs.claim(conn, "predecessor", 120, kinds={"notebook.reembed"})
        assert predecessor_job is not None
        await jobs.complete(conn, predecessor_job)
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        successor_job = await jobs.claim(conn, "successor", 120, kinds={"notebook.reembed"})
    assert successor_job is not None
    async with db.connection() as conn:
        initial = await vectors.active(conn)
        predecessor = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": predecessor_job.id, "previous_set": initial.id},
        )
        successor = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": successor_job.id, "previous_set": predecessor.id},
        )
        async with transaction(conn):
            await vectors.switch_active(conn, predecessor.id)
            await vectors.switch_active(conn, successor.id)
    worker = Worker(db.registry)
    try:
        await worker.tick()
        async with db.connection() as conn:
            assert predecessor.id in {item.id for item in await vectors.list_sets(conn)}
        async with db.connection() as conn, transaction(conn):
            await jobs.complete(conn, successor_job)
        await worker.tick()
        async with db.connection() as conn:
            assert predecessor.id not in {item.id for item in await vectors.list_sets(conn)}
            assert (await vectors.active(conn)).id == successor.id
    finally:
        worker.stop()
        await worker.drain()


async def test_cleanup_resumes_after_table_was_dropped(db: Sandbox) -> None:
    vector = await FakeEmbedder().embed_query("Missing question")
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"}, max_attempts=1)
        job = await jobs.claim(conn, "interrupted-cleanup", 120, kinds={"notebook.reembed"})
    assert job is not None
    async with db.connection() as conn:
        old = await vectors.active(conn)
        target = await vectors.create_set(
            conn,
            "fake",
            FakeEmbedder.model,
            384,
            {"reembed_job": job.id, "previous_set": old.id},
        )
        gap_id = new_id()
        async with transaction(conn):
            await execute(
                conn,
                "insert into knowledge_gaps(id,question,last_asked_at) values(:id,:question,:at)",
                {"id": gap_id, "question": "Missing question", "at": now()},
            )
            await learn_content.stage_gap_embeddings(conn, target, [gap_id], [vector])
            await jobs.fail(conn, job, "terminal")
            await execute(
                conn,
                "update embedding_sets set lifecycle='dropping' where id=:id",
                {"id": target.id},
            )
        await execute(conn, f"drop table {identifier(target.table_name)} purge")
    worker = Worker(db.registry)
    try:
        await worker.tick()
        await worker.drain()
    finally:
        worker.stop()
        await worker.drain()
    async with db.connection() as conn:
        assert all(item.id != target.id for item in await vectors.list_sets(conn))
        assert not await one(
            conn,
            "select gap_id from knowledge_gap_vec_stage where embedding_set_id=:id",
            {"id": target.id},
        )
