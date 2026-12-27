"""Readers retry when a rebuild drops the vector table they captured."""

import oracledb
import pytest
from answer_data import seed
from conftest import Sandbox

from glm.db.sql import execute, identifier, one, transaction
from glm.embed import FakeEmbedder
from glm.jobs.context import JobContext
from glm.jobs.handlers.reembed import reembed
from glm.learn.runtime import Runtime
from glm.learn.search import SearchItem
from glm.learn.service import suggest
from glm.learn.settings import Policy
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import jobs, learn, retrieval, vectors


async def rebuild_job(db: Sandbox) -> JobContext:
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        job = await jobs.claim(conn, "reader-race-rebuild", 120, kinds={"notebook.reembed"})
    assert job is not None
    db.registry.settings.lease_seconds = 120
    return JobContext(db.registry, db.slug, job)


async def test_search_retries_after_vector_table_is_dropped(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db.registry, db.slug, [("Evidence", "Thermal limits protect the device.")])
    ctx = await rebuild_job(db)
    original = retrieval.search
    seen: list[str] = []

    async def switch_before_statement(conn, request, item, *args):
        seen.append(item.id)
        if len(seen) == 1:
            await reembed(ctx, ctx.job.payload)
        return await original(conn, request, item, *args)

    monkeypatch.setattr(retrieval, "search", switch_before_statement)
    result = await search(
        db.registry, db.slug, SearchRequest(query="thermal limits", mode="hybrid")
    )
    async with db.connection() as conn:
        active = await vectors.active(conn)
    assert result.hits and result.hits[0].source.title == "Evidence"
    assert len(seen) == 2 and seen[0] != seen[1] == active.id


async def test_suggest_retries_after_vector_table_is_dropped(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db.registry, db.slug, [("Evidence", "Thermal limits protect the device.")])
    ctx = await rebuild_job(db)
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "learn.test", {})
        job = await jobs.claim(conn, "reader-race-learn", 120, kinds={"learn.test"})
    assert job is not None
    runtime = Runtime(JobContext(db.registry, db.slug, job), Policy())
    candidate = SearchItem(url="https://candidate.example/research", title="Thermal limits")
    original = FakeEmbedder.embed_query
    calls = 0

    async def switch_after_embedding(self: FakeEmbedder, text: str) -> list[float]:
        nonlocal calls
        vector = await original(self, text)
        calls += 1
        if calls == 1:
            await reembed(ctx, ctx.job.payload)
        return vector

    monkeypatch.setattr(FakeEmbedder, "embed_query", switch_after_embedding)
    added = await suggest(runtime, [candidate])
    async with db.connection() as conn:
        checkpoint = await learn.checkpoint(
            conn, runtime.owner, f"suggest:None:{learn.url_hash(candidate.url)}"
        )
        inbox = await learn.listing(conn, "inbox")
    assert added == 1, checkpoint
    assert len(inbox["items"]) == 1
    assert calls == 2


async def test_search_does_not_retry_when_active_table_is_missing(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.connection() as conn:
        active = await vectors.active(conn)
        await execute(conn, f"drop table {identifier(active.table_name)} purge")
    original = retrieval.search
    calls = 0

    async def count_statements(conn, *args):
        nonlocal calls
        calls += 1
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", count_statements)
    with pytest.raises(oracledb.DatabaseError, match="ORA-00942"):
        await search(db.registry, db.slug, SearchRequest(query="thermal", mode="vector"))
    assert calls == 1


async def test_search_retries_a_missing_vector_table_only_once(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db.registry, db.slug, [("Evidence", "Thermal limits protect the device.")])
    rebuilds = [await rebuild_job(db), await rebuild_job(db)]
    original = retrieval.search
    calls = 0

    async def switch_before_each_statement(conn, *args):
        nonlocal calls
        ctx = rebuilds[calls]
        calls += 1
        await reembed(ctx, ctx.job.payload)
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", switch_before_each_statement)
    with pytest.raises(oracledb.DatabaseError, match="ORA-00942"):
        await search(db.registry, db.slug, SearchRequest(query="thermal", mode="vector"))
    assert calls == 2


async def test_search_does_not_retry_an_unrelated_missing_table(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db.registry, db.slug, [("Evidence", "Thermal limits protect the device.")])
    ctx = await rebuild_job(db)
    original = retrieval.search
    calls = 0

    async def missing_other_table(conn, *args):
        nonlocal calls
        calls += 1
        if calls == 1:
            await reembed(ctx, ctx.job.payload)
            await one(conn, "select * from missing_other_table")
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", missing_other_table)
    with pytest.raises(oracledb.DatabaseError, match="ORA-00942"):
        await search(db.registry, db.slug, SearchRequest(query="thermal", mode="vector"))
    assert calls == 1
