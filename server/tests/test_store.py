import hashlib

import pytest
from conftest import Sandbox, present

from glm.db.sql import Connection, execute, one, rows
from glm.dto import ChunkInput, NotebookPatch, SourceCreate, SourceFilters, SourcePatch, TokenCreate
from glm.embed.fake import FakeEmbedder
from glm.store import audit, blobs, chunks, notebook, sources, stats, tokens, vectors


def whole(text: str) -> list[ChunkInput]:
    return [ChunkInput(text_content=text, char_start=0, char_end=len(text))]


async def test_blobs(conn: Connection) -> None:
    data = b"hello" * 3000
    first = await blobs.put(conn, data, "text/plain")
    assert first.sha256 == hashlib.sha256(data).hexdigest()

    async def parts():
        yield data[:10]
        yield data[10:]

    second = await blobs.put(conn, parts(), "ignored/type")
    assert first == second
    assert await blobs.exists(conn, first.sha256)
    assert await blobs.size(conn, first.sha256) == len(data)
    assert await blobs.get(conn, first.sha256) == data
    assert b"".join([p async for p in blobs.stream(conn, first.sha256, 123)]) == data
    assert await blobs.get(conn, "a" * 64) is None
    assert await blobs.size(conn, "a" * 64) is None
    empty = await blobs.put(conn, b"")
    assert await blobs.get(conn, empty.sha256) == b""
    assert await one(conn, "select count(*) n from blobs") == {"n": 2}


async def test_sources_versions_chunks_vectors(conn: Connection) -> None:
    fake = FakeEmbedder()
    source = await sources.create(conn, SourceCreate(kind="text", title="研究", metadata={"a": 1}))
    text = "第一段 😀\nSecond passage about databases."
    cut = text.index("\n") + 1
    inputs = [
        ChunkInput(text_content=text[:cut], char_start=0, char_end=cut),
        ChunkInput(text_content=text[cut:], char_start=cut, char_end=len(text)),
    ]
    vector = await fake.embed_documents([chunk.text_content for chunk in inputs])
    version = await sources.add_version(
        conn, source.id, text, inputs, embeddings=vector, structure={"headings": ["研究"]}
    )
    assert version.version == 1 and version.changed
    await conn.commit()
    assert present(await sources.get(conn, source.id)).current_version == 1
    listed = await chunks.list_version(conn, source.id, 1)
    assert [c.id for c in listed] == version.chunk_ids
    assert present(await chunks.get(conn, version.chunk_ids[0])).source_title == "研究"
    assert await chunks.neighbours(conn, version.chunk_ids[1]) == listed
    assert await chunks.read_range(conn, source.id, 1, 0, cut) == text[:cut]
    with pytest.raises(ValueError):
        await chunks.read_range(conn, source.id, 1, 0, 10000)
    hits = await vectors.nearest(conn, vector[1], filters=SourceFilters(provenance="original"))
    assert hits[0].chunk.id == version.chunk_ids[1]
    before = await sources.get(conn, source.id)
    same = await sources.add_version(conn, source.id, text, inputs)
    after = await sources.get(conn, source.id)
    assert not same.changed and same.version == 1
    assert before is not None and after is not None
    assert before.last_checked_at is not None and after.last_checked_at is not None
    assert after.last_changed_at == before.last_changed_at
    assert after.last_checked_at >= before.last_checked_at
    # A failure after version/chunk inserts must preserve the caller's earlier writes.
    await notebook.update(conn, NotebookPatch(icon="book"))
    with pytest.raises(ValueError, match="components"):
        await sources.add_version(
            conn, source.id, "different", whole("different"), embeddings=[[1.0]]
        )
    assert present(await sources.get(conn, source.id)).current_version == 1
    assert present(await notebook.get(conn)).icon == "book"
    newer = await sources.add_version(
        conn,
        source.id,
        "新版本",
        whole("新版本"),
        embeddings=await fake.embed_documents(["新版本"]),
    )
    assert newer.version == 2
    assert await chunks.get(conn, version.chunk_ids[0]) is None
    assert (await vectors.nearest(conn, vector[1]))[0].chunk.version == 2
    # Long CLOBs must survive STANDARD string limits without truncation.
    long_text = "繁體中文 mixed 😀" * 1000
    await sources.add_version(conn, source.id, long_text, whole(long_text))
    assert await chunks.read_range(conn, source.id, 3, 0, len(long_text)) == long_text
    await sources.update(conn, source.id, SourcePatch(enabled=False, metadata={"b": 2}))
    assert not await vectors.nearest(conn, vector[0])
    await sources.set_status(conn, source.id, "failed", "extraction failed")
    assert present(await sources.get(conn, source.id)).status_detail == "extraction failed"
    await sources.soft_delete(conn, source.id)
    assert await sources.get(conn, source.id) is None
    assert present(await sources.get(conn, source.id, include_deleted=True)).deleted_at is not None
    await sources.hard_delete(conn, source.id)
    assert await chunks.get(conn, version.chunk_ids[0]) is None
    assert await one(conn, "select count(*) n from source_versions") == {"n": 0}


async def test_source_filters_pagination_and_rollback(conn: Connection) -> None:
    first = await sources.create(
        conn, SourceCreate(kind="note", provenance="derived", enabled=False)
    )
    second = await sources.create(conn, SourceCreate(kind="text"))
    page = await sources.list_sources(conn, limit=1)
    assert len(page.items) == 1 and page.next_cursor
    page2 = await sources.list_sources(conn, limit=1, cursor=page.next_cursor)
    assert page2.next_cursor is None and len(page2.items) == 1
    assert {page.items[0].id, page2.items[0].id} == {first.id, second.id}
    filtered = await sources.list_sources(
        conn, SourceFilters(kind="note", provenance="derived", enabled=False, status="pending")
    )
    assert filtered.items == [first]
    with pytest.raises(ValueError):
        await sources.list_sources(conn, cursor="invalid")
    await conn.rollback()
    assert not (await sources.list_sources(conn)).items


async def test_embedding_sets_and_stats(db: Sandbox) -> None:
    async with db.connection() as conn:
        original = await vectors.active(conn)
        second = await vectors.create_set(conn, "fake", "other", 8)
        assert not second.is_active
        with pytest.raises(ValueError):
            await vectors.drop_set(conn, original.id)
        await vectors.switch_active(conn, second.id)
        assert (await vectors.active(conn)).id == second.id
        await conn.rollback()
        assert (await vectors.active(conn)).id == original.id
        await vectors.switch_active(conn, second.id)
        await conn.commit()
        await vectors.drop_set(conn, original.id)
        source = await sources.create(conn, SourceCreate(kind="text"))
        version = await sources.add_version(
            conn,
            source.id,
            "source text",
            whole("source text"),
            embeddings=[[1.0] * 8],
            embedding_set_id=second.id,
        )
        await vectors.write(conn, second.id, version.chunk_ids, [[2.0] * 8])
        await blobs.put(conn, b"blob data" * 3000)
        await conn.commit()
        measured = await stats.get(conn, 7)
        assert set(measured.bytes_by_category) == {
            "raw_files",
            "text",
            "vectors",
            "indexes",
            "models",
            "other",
        }
        assert measured.total_bytes == sum(measured.bytes_by_category.values())
        assert (
            measured.total_bytes
            == present(await one(conn, "select sum(bytes) n from user_segments"))["n"]
        )
        assert measured.quota_bytes == 7 * 1024**3 and measured.chunks == measured.vectors == 1
        assert measured.sources_by_status == {"ready": 1}
        assert all(
            measured.bytes_by_category[k] > 0 for k in ("raw_files", "text", "vectors", "indexes")
        )
        with pytest.raises(ValueError, match="changed"):
            await sources.add_version(
                conn,
                source.id,
                "changed",
                whole("changed"),
                embeddings=[[1.0] * 8],
                embedding_set_id=original.id,
            )


async def test_tokens_audit(conn: Connection) -> None:
    issued = await tokens.create(conn, TokenCreate(name="Reader", scopes=["read"]))
    assert issued.token not in str(await one(conn, "select * from access_tokens"))
    assert present(await tokens.verify(conn, issued.token)).id == issued.record.id
    assert await tokens.verify(conn, "wrong") is None
    assert (await tokens.list_tokens(conn)).items[0].last_used_at
    entry = await audit.append(
        conn,
        "user:owner",
        "token.created",
        target_kind="token",
        target_id=issued.record.id,
        detail={"name": "Reader"},
    )
    assert (await audit.list_entries(conn)).items == [entry]
    with pytest.raises(Exception, match="append-only"):
        await execute(conn, "delete from audit_log")
    await tokens.revoke(conn, issued.record.id)
    assert await tokens.verify(conn, issued.token) is None
    expired = await tokens.create(conn, TokenCreate(name="Expire"))
    await execute(
        conn,
        "update access_tokens set expires_at=systimestamp-interval '1' day where id=:id",
        {"id": expired.record.id},
    )
    assert await tokens.verify(conn, expired.token) is None
    with pytest.raises(ValueError):
        await tokens.create(conn, TokenCreate(name="Bad", scopes=["unknown"]))


async def test_resume_dropping_set(db: Sandbox) -> None:
    async with db.connection() as conn:
        original = await vectors.active(conn)
        dropping = await vectors.create_set(conn, "fake", "unused", 8)
        await execute(
            conn, "update embedding_sets set lifecycle='dropping' where id=:id", {"id": dropping.id}
        )
        await conn.commit()
        with pytest.raises(ValueError, match="being dropped"):
            await vectors.switch_active(conn, dropping.id)
        await conn.rollback()
        await vectors.drop_set(conn, dropping.id)
        assert (await vectors.active(conn)).id == original.id
        assert len(await vectors.list_sets(conn)) == 1


async def test_vector_index_storage(db: Sandbox) -> None:
    async with db.connection() as conn:
        active = await vectors.active(conn)
        source = await sources.create(conn, SourceCreate(kind="text"))
        passages = [f"Passage number {i}." for i in range(150)]
        text = "\n".join(passages)
        offset = 0
        inputs = []
        for passage in passages:
            inputs.append(
                ChunkInput(text_content=passage, char_start=offset, char_end=offset + len(passage))
            )
            offset += len(passage) + 1
        await sources.add_version(
            conn, source.id, text, inputs, embeddings=await FakeEmbedder().embed_documents(passages)
        )
        await conn.commit()
        before = await stats.get(conn)
        await execute(
            conn,
            f"""create vector index test_ivf on {active.table_name}(embedding)
            organization neighbor partitions distance cosine with target accuracy 90""",
        )
        after = await stats.get(conn)
        assert after.bytes_by_category["indexes"] > before.bytes_by_category["indexes"]
        assert after.total_bytes == sum(after.bytes_by_category.values())


async def test_single_and_bulk_reads_share_oracle_value_semantics(conn: Connection) -> None:
    sql = """
        select level as "Rank", :title as title, null as missing,
               json('{"values":[1, 2.5, {"count":3}]}') as detail
        from dual connect by level <= :n order by 1
    """
    binds = {"title": "檔案 😀", "n": 125}
    first = await one(conn, sql, binds)
    result = await rows(conn, sql, binds)
    assert len(result) == 125
    assert (
        first
        == result[0]
        == {
            "rank": 1,
            "title": binds["title"],
            "missing": None,
            "detail": {"values": [1, 2.5, {"count": 3}]},
        }
    )
    assert isinstance(result[-1]["detail"]["values"][0], int)
    assert isinstance(result[-1]["detail"]["values"][1], float)
    assert await one(conn, "select 1 from dual where 1=0") is None
    assert await rows(conn, "select 1 from dual where 1=0") == []
