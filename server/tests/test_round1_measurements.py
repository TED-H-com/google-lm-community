"""Measurements against the real Oracle driver and database, not mocked DB responses."""

import asyncio
import time
from typing import Any

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args, present

from glm.api.app import create_app
from glm.db import embedding, lifecycle
from glm.db.models import MODEL_NAME
from glm.db.sql import execute, one, transaction
from glm.dto import ChunkInput, SourceCreate, TokenCreate
from glm.embed import FakeEmbedder, OracleOnnxEmbedder, estimate_tokens
from glm.jobs.worker import Worker
from glm.store import jobs, sources, tokens, vectors

pytestmark = pytest.mark.oracle_exclusive


@pytest.fixture
def statements(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, int]]:
    # Count warm-cache SQL, independently of pauses imposed by other host workers.
    # Explicit invalidation still has to work; cache expiry is not the measured operation.
    db.registry.settings.readiness_ttl = 3600
    calls: list[tuple[str, str, int]] = []
    execute = oracledb.AsyncCursor.execute
    executemany = oracledb.AsyncCursor.executemany

    async def counted(cursor: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(("execute", sql, 1))
        return await execute(cursor, sql, *args, **kwargs)

    async def counted_many(cursor: Any, sql: str, parameters: Any, **kwargs: Any) -> Any:
        calls.append(("executemany", sql, len(parameters)))
        return await executemany(cursor, sql, parameters, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    monkeypatch.setattr(oracledb.AsyncCursor, "executemany", counted_many)
    return calls


async def test_request_statements(db: Sandbox, statements: list[tuple[str, str, int]]) -> None:
    async with db.connection() as conn:
        issued = await tokens.create(conn, TokenCreate(name="measurement"))
        await conn.commit()
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {issued.token}"},
    ) as client:
        await client.get("/api/v1/notebooks/test")
        await app.state.token_usage.drain()
        statements.clear()
        start = time.perf_counter()
        response = await client.get("/api/v1/notebooks/test")
        elapsed = time.perf_counter() - start
        assert response.status_code == 200, response.text
        assert len(statements) == 2
        assert all(sql.lstrip().lower().startswith("select") for _, sql, _ in statements)
        print(
            "REQUEST",
            len(statements),
            "statements",
            round(elapsed, 4),
            "seconds",
            [sql.split()[0:4] for _, sql, _ in statements],
        )


@pytest.mark.parametrize("repetitions", [0, 30])
async def test_large_version(
    db: Sandbox, statements: list[tuple[str, str, int]], repetitions: int
) -> None:
    passages = [
        f"Passage {i} about database research. " + CORPORA["English"] * repetitions
        for i in range(2000)
    ]
    text = "\n".join(passages)
    offset, inputs = 0, []
    for passage in passages:
        inputs.append(
            ChunkInput(text_content=passage, char_start=offset, char_end=offset + len(passage))
        )
        offset += len(passage) + 1
    embeddings = await FakeEmbedder().embed_documents(passages)
    async with db.connection() as conn:
        source = await sources.create(conn, SourceCreate(kind="text"))
        async with oracledb.connect_async(**admin_args()) as admin:
            before = await roundtrips(admin, conn.session_id)
        statements.clear()
        start = time.perf_counter()
        result = await sources.add_version(conn, source.id, text, inputs, embeddings=embeddings)
        await conn.commit()
        elapsed = time.perf_counter() - start
        assert len(result.chunk_ids) == 2000
        count = len(statements)
        assert count <= 12
        assert [n for operation, _, n in statements if operation == "executemany"] == [2000, 2000]
        assert elapsed < 10
        async with oracledb.connect_async(**admin_args()) as admin:
            trips = await roundtrips(admin, conn.session_id) - before
        assert trips < 40
        active = await vectors.active(conn)
        assert present(await one(conn, f"select count(*) n from {active.table_name}"))["n"] == 2000
        print(
            "VERSION",
            count,
            "statements",
            trips,
            "network round trips",
            round(elapsed, 4),
            "seconds",
        )


async def roundtrips(admin: oracledb.AsyncConnection, sid: int) -> int:
    row = await one(
        admin,
        """select s.value from v$sesstat s join v$statname n
        on n.statistic#=s.statistic# where s.sid=:sid
        and n.name='SQL*Net roundtrips to/from client'""",
        {"sid": sid},
    )
    return present(row)["value"]


CORPORA = {
    "English": "The researcher studies database systems and scientific evidence. ",
    "Traditional Chinese": "研究人員使用資料庫整理科學證據，並且比較不同的結果。",
    "Mixed": "研究資料庫 database systems support scientific research。 ",
}


@pytest.mark.onnx
async def test_measure_model_limit(raw_db: Sandbox) -> None:
    await lifecycle.initialize(raw_db.registry, "test", "Model measurement", "oracle_onnx")
    async with raw_db.connection() as conn:
        for language, unit in CORPORA.items():
            text = unit * 300

            async def difference(offset: int, text: str = text) -> float:
                prefix = "passage: " + text[:offset] + "\n"
                a, b = await embedding.embed_batch(
                    conn,
                    MODEL_NAME,
                    [
                        prefix + "Bananas are yellow. 香蕉是黃色的。",
                        prefix + "Telescopes observe distant galaxies. 望遠鏡觀察星系。",
                    ],
                )
                return max(abs(x - y) for x, y in zip(a, b, strict=True))

            lo, hi = 0, 6000
            assert await difference(lo) > 0
            assert await difference(hi) == 0
            while hi - lo > 1:
                middle = (lo + hi) // 2
                if await difference(middle) > 0:
                    lo = middle
                else:
                    hi = middle
            print(
                "LIMIT",
                language,
                "last influencing prefix chars",
                lo,
                "first insensitive prefix chars",
                hi,
                "UTF8 bytes",
                len(text[:hi].encode()),
                "words",
                len(text[:hi].split()),
            )
            assert hi == {"English": 3295, "Traditional Chinese": 1014, "Mixed": 2919}[language]
            # Size the entire header/prefix/tail, not just the body. No tokenizer used.
            marker = "\nTelescopes observe distant galaxies. 望遠鏡觀察星系。"
            fit_lo, fit_hi = 0, hi
            while fit_hi - fit_lo > 1:
                m = (fit_lo + fit_hi) // 2
                if estimate_tokens("passage: " + text[:m] + marker) <= 512:
                    fit_lo = m
                else:
                    fit_hi = m
            assert len(text[:fit_lo].encode()) > 480
            assert await difference(fit_lo) > 1e-6
            embedder = OracleOnnxEmbedder(raw_db.registry, "test")
            assert embedder.max_input_tokens == 512
            assert embedder.prepare(text[:fit_lo] + marker) == "passage: " + text[:fit_lo] + marker
            print(
                "ESTIMATOR_FIT",
                language,
                fit_lo,
                "chars",
                len(text[:fit_lo].encode()),
                "bytes",
                estimate_tokens("passage: " + text[:fit_lo] + marker),
                "estimated tokens",
            )
            print("SWEEP", language, [(n, await difference(n)) for n in range(hi - 4, hi + 5)])
        vectors = await embedding.embed_batch(conn, MODEL_NAME, ["中" * 2000, "研究資料庫"])
        assert len(vectors) == 2 and all(len(v) == 384 for v in vectors)


async def test_cache_callback_invalidation(
    db: Sandbox, statements: list[tuple[str, str, int]]
) -> None:
    await db.registry.probe("test")
    statements.clear()
    for _ in range(4):
        assert (await db.registry.probe("test")).state == "ready"
        async with db.connection() as conn:
            assert present(await one(conn, "select sessiontimezone tz from dual"))["tz"] == "+00:00"
    assert len(statements) == 4  # No repeated ALTER or migration/notebook/count probes.
    from glm.db import migrations

    async with db.connection() as conn:
        await migrations.migrate(conn)
    statements.clear()
    await db.registry.probe("test")
    # An open fence is read once before its share lock and again under that lock.
    assert len(statements) == 4
    async with db.connection() as conn:
        await execute(conn, "drop table notebook cascade constraints purge")
    # A stale positive cache must be invalidated by the actual request's schema error.
    with pytest.raises(oracledb.Error):
        async with db.connection() as conn:
            await one(conn, "select * from notebook")
    assert (await db.registry.probe("test")).state == "unreachable"


async def test_idle_backoff_unknown_kinds(
    db: Sandbox, statements: list[tuple[str, str, int]]
) -> None:
    worker = Worker(db.registry)
    assert await worker.tick(respect_backoff=True, now=0) == 0
    statements.clear()
    assert await worker.tick(respect_backoff=True, now=1) == 0
    assert not statements
    assert await worker.tick(respect_backoff=True, now=2) == 0
    assert len(statements) == 1
    assert worker._next_poll["test"] == 6
    await worker.tick(respect_backoff=True, now=6)
    assert worker._next_poll["test"] == 14
    await worker.tick(respect_backoff=True, now=14)
    assert worker._next_poll["test"] == 24
    async with db.connection() as conn, transaction(conn):
        unknown = await jobs.enqueue(conn, "future.feature", priority=100)
        supported = await jobs.enqueue(conn, "noop")
    assert await worker.tick(respect_backoff=True, now=15) == 1  # Same-process enqueue wakes it.
    await worker.drain()
    async with db.connection() as conn:
        assert present(await jobs.get(conn, supported.id)).state == "succeeded"
        untouched = present(await jobs.get(conn, unknown.id))
        assert untouched.state == "queued" and untouched.attempts == 0
        listing = await jobs.list_jobs(conn, supported_kinds=worker.handlers)
        assert next(j for j in listing.items if j.id == unknown.id).waiting_for_worker
        check = await lifecycle.check(conn, handler_kinds=worker.handlers)
        assert not check.checks["job_handlers"]
        assert "future.feature" in check.details["job_handlers"]
    assert await worker.tick() == 0
    print(
        "IDLE warm poll: 1 statement; expired readiness: +2; "
        "max interval: 10 s; unknown kind untouched"
    )


async def test_slow_notebook_does_not_stall_healthy_worker(db: Sandbox) -> None:
    accepted = asyncio.Event()
    writers: list[asyncio.StreamWriter] = []

    def blackhole(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        accepted.set()

    server = await asyncio.start_server(blackhole, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with db.path.open("a") as file:
        file.write(
            f'\n[databases.slow]\ndsn="127.0.0.1:{port}/absent"\nuser="X"\npassword="unused"\n'
        )
    # The deadlines below are far apart on purpose: this runs on a shared machine, and what
    # it must tell apart is "a healthy notebook's job finishes while another notebook's
    # connection attempt is still blocked" from "it waits for that attempt" (twenty seconds).
    db.registry.settings.connect_timeout = 20
    db.registry.settings.query_timeout = 0.5
    db.registry.settings.worker_poll_seconds = 0.02
    worker = Worker(db.registry)
    run = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(accepted.wait(), 5)
        # More than one round is important: a gather-on-all loop would stall round two.
        for _ in range(2):
            async with db.connection() as conn, transaction(conn):
                job = await jobs.enqueue(conn, "noop")

            async def completed(job_id: str = job.id) -> None:
                while True:
                    async with db.connection() as conn:
                        current = present(await jobs.get(conn, job_id))
                    if current.state == "succeeded":
                        return
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(completed(), 6)
        assert (await db.registry.probe("test")).state == "ready"
        assert not worker._polls["slow"].done()  # TLS/connect deadline is still running.
        async with db.connection() as conn:
            start = time.perf_counter()
            with pytest.raises(oracledb.Error):
                await execute(conn, "begin dbms_session.sleep(8); end;")
            assert time.perf_counter() - start < 5  # Independent per-call timeout.
        print(
            "SLOW_DATABASE healthy worker completed two polling rounds during a blocked handshake"
        )
    finally:
        # Close the deliberately nonresponsive peer even if worker cancellation fails.
        server.close()
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        await server.wait_closed()
        worker.stop()
        await asyncio.wait_for(run, 10)


async def test_token_usage_throttle_and_response_before_write(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="throttle"))
    app = create_app(registry=db.registry)
    # Hold the token row lock so a foreground last-used UPDATE would block the response.
    async with db.connection() as locked:
        await one(
            locked, "select id from access_tokens where id=:id for update", {"id": token.record.id}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token.token}"},
        ) as client:
            result = await asyncio.wait_for(client.get("/api/v1/notebooks/test"), 0.5)
            assert result.status_code == 200
        await locked.rollback()
    await app.state.token_usage.drain()
    async with db.connection() as conn, transaction(conn):
        first = present(await tokens.verify(conn, token.token, record_use=False))
        assert first.last_used_at
        assert not await tokens.touch(conn, token.record.id)
        assert present(await tokens.verify(conn, token.token)).last_used_at == first.last_used_at
        await execute(
            conn,
            "update access_tokens set last_used_at=systimestamp-interval '2' minute where id=:id",
            {"id": token.record.id},
        )
        assert await tokens.touch(conn, token.record.id)
    await app.state.token_usage.close()
