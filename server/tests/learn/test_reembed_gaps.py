"""Knowledge gaps survive embedding-set changes and archive restores."""
# ruff: noqa: F811

from datetime import timedelta
from pathlib import Path

import pytest
from answer_data import seed
from archive_support import FAST, target  # noqa: F401
from learn_support import Sandbox

from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db.sql import execute, one, transaction
from glm.dto import new_id, now
from glm.embed import FakeEmbedder
from glm.jobs.context import JobContext
from glm.jobs.handlers.reembed import reembed
from glm.learn import stages
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.store import chat, ingestion, jobs, learn, learn_content, vectors

QUESTION = "What is the thermal limit of the device?"


async def make_gap(db: Sandbox, *, different_vector: bool = False) -> str:
    vector = await FakeEmbedder().embed_query(QUESTION)
    if different_vector:
        vector = [1.0] + [0.0] * (len(vector) - 1)
    gap_id = new_id()
    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        await execute(
            conn,
            "insert into knowledge_gaps "
            "(id,question,embedding,embedding_set_id,last_asked_at) "
            "values(:id,:question,:embedding,:set_id,:at)",
            {
                "id": gap_id,
                "question": QUESTION,
                "embedding": vectors.as_vector(vector, active.dims),
                "set_id": active.id,
                "at": now() - timedelta(days=1),
            },
        )
    return gap_id


async def assert_gap_matches(db: Sandbox, gap_id: str, *, asked_count: int = 2) -> None:
    vector = await FakeEmbedder().embed_query(QUESTION)
    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        gap = await one(
            conn,
            "select embedding_set_id, vector_distance(embedding,:v,COSINE) distance "
            "from knowledge_gaps where id=:id",
            {"v": vectors.as_vector(vector, active.dims), "id": gap_id},
        )
        assert gap is not None
        assert gap["embedding_set_id"] == active.id
        assert abs(gap["distance"]) < 0.0001
        thread = await chat.create_thread(conn)
        message_id = new_id()
        await execute(
            conn,
            "insert into messages(id,thread_id,role,content,status) "
            "values(:id,:thread,'assistant','missing','completed')",
            {"id": message_id, "thread": thread.id},
        )
        matched = await learn_content.observe_gap(
            conn,
            {"id": message_id, "question": QUESTION, "gap": "", "created_at": now()},
            vector,
            active,
            0.88,
        )
        assert matched["id"] == gap_id
        assert matched["asked_count"] == asked_count


async def test_reembed_migrates_gap_vectors_before_switch(db: Sandbox) -> None:
    gap_id = await make_gap(db, different_vector=True)
    async with db.connection() as conn, transaction(conn):
        old = await vectors.active(conn)
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        job = await jobs.claim(conn, "gap-reembed", 120, kinds={"notebook.reembed"})
    assert job is not None
    db.registry.settings.lease_seconds = 120
    await reembed(JobContext(db.registry, db.slug, job), job.payload)
    async with db.connection() as conn:
        assert (await vectors.active(conn)).id != old.id
    await assert_gap_matches(db, gap_id)


async def test_gap_created_during_reembed_is_included_before_switch(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.connection() as conn, transaction(conn):
        old = await vectors.active(conn)
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        job = await jobs.claim(conn, "gap-reembed", 120, kinds={"notebook.reembed"})
    assert job is not None
    db.registry.settings.lease_seconds = 120
    original = ingestion.finish_reembed
    added: list[str] = []

    async def add_gap_before_finish(conn, set_id, old_id, owner):
        if not added:
            added.append(await make_gap(db))
            assert not await original(conn, set_id, old_id, owner)
            assert (await vectors.active(conn)).id == old.id
            return False
        return await original(conn, set_id, old_id, owner)

    monkeypatch.setattr(ingestion, "finish_reembed", add_gap_before_finish)
    await reembed(JobContext(db.registry, db.slug, job), job.payload)
    assert len(added) == 1
    await assert_gap_matches(db, added[0])


async def test_restore_with_changed_embedding_reembeds_gaps(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    await seed(db.registry, db.slug, [("Evidence", "An original passage.")])
    gap_id = await make_gap(db, different_vector=True)
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update embedding_sets set model='old-model' where is_active=1")
    path = tmp_path / "gap-mismatch.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["reembedding"] is not None
    await assert_gap_matches(target, gap_id)
    async with target.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "restored-gap-reembed", 120, kinds={"notebook.reembed"})
    assert job is not None
    target.registry.settings.lease_seconds = 120
    await reembed(JobContext(target.registry, target.slug, job), job.payload)
    await assert_gap_matches(target, gap_id, asked_count=3)


@pytest.mark.parametrize("evidence", ["partial", "grounded"])
async def test_collect_retries_when_the_set_changes_during_embedding(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    gap_id = await make_gap(db)
    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
        user_id, message_id = sorted((new_id(), new_id()))
        await execute(
            conn,
            "insert into messages(id,thread_id,role,content,status,metadata) "
            "values(:id,:thread,'user',:question,'completed',:metadata)",
            {"id": user_id, "thread": thread.id, "question": QUESTION, "metadata": {}},
        )
        await execute(
            conn,
            "insert into messages(id,thread_id,role,content,status,metadata) "
            "values(:id,:thread,'assistant','answer','completed',:metadata)",
            {"id": message_id, "thread": thread.id, "metadata": {"evidence": evidence}},
        )
        await jobs.enqueue(conn, "learn.test", {})
        learn_job = await jobs.claim(conn, "gap-collect", 120, kinds={"learn.test"})
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        embed_job = await jobs.claim(conn, "gap-switch", 120, kinds={"notebook.reembed"})
    assert learn_job is not None and embed_job is not None
    db.registry.settings.lease_seconds = 120
    original = FakeEmbedder.embed_query
    switched = False

    async def switch_during_embedding(self: FakeEmbedder, text: str) -> list[float]:
        nonlocal switched
        vector = await original(self, text)
        if not switched:
            switched = True
            await reembed(JobContext(db.registry, db.slug, embed_job), embed_job.payload)
        return vector

    monkeypatch.setattr(FakeEmbedder, "embed_query", switch_during_embedding)
    result = await stages.collect(Runtime(JobContext(db.registry, db.slug, learn_job), Policy()))
    assert switched and not result.get("errors")
    async with db.connection() as conn:
        gap = await learn.get(conn, "gaps", gap_id)
        assert gap["state"] == ("answered" if evidence == "grounded" else "open")
        assert gap["asked_count"] == (1 if evidence == "grounded" else 2)
        count = await one(conn, "select count(*) n from knowledge_gaps")
        assert count is not None and count["n"] == 1
