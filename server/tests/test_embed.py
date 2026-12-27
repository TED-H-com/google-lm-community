import math
from pathlib import Path

import pytest
from conftest import Sandbox, present

from glm.db import lifecycle, models
from glm.db.sql import one, rows
from glm.dto import ChunkInput, SourceCreate
from glm.embed import FakeEmbedder, OracleOnnxEmbedder, for_notebook
from glm.embed.oracle import InputTruncatedWarning
from glm.store import sources, stats, vectors


async def test_fake(db: Sandbox) -> None:
    fake = FakeEmbedder(7)
    document = (await fake.embed_documents(["中文 mixed text"]))[0]
    assert len(document) == 7
    assert document == await fake.embed_query("中文 mixed text")
    assert math.isclose(sum(v * v for v in document), 1)
    assert document != await fake.embed_query("different")
    assert isinstance(await for_notebook(db.registry, db.slug), FakeEmbedder)


@pytest.mark.onnx
async def test_onnx_cross_lingual(raw_db: Sandbox) -> None:
    # Use the supplied immutable file. In a fresh environment, glm models fetch populates it.
    path = await models.fetch(raw_db.registry.settings)
    assert path.is_file()
    await lifecycle.initialize(raw_db.registry, raw_db.slug, "Multilingual", "oracle_onnx")
    await lifecycle.initialize(raw_db.registry, raw_db.slug, "Ignored", "oracle_onnx")
    embedder = await for_notebook(raw_db.registry, raw_db.slug)
    assert isinstance(embedder, OracleOnnxEmbedder)
    texts = [
        "台灣的首都是臺北，這是一個充滿活力的城市。",
        "A database stores information using tables, indexes, and transactions.",
        "Baking bread requires flour, water, yeast, and heat.",
    ]
    embeddings = await embedder.embed_documents(texts)
    assert len(embeddings) == 3 and all(len(v) == 384 for v in embeddings)
    english_query = await embedder.embed_query("What is the capital city of Taiwan?")
    chinese_query = await embedder.embed_query("資料庫如何儲存資訊？")
    async with raw_db.connection() as conn:
        for text, embedding in zip(texts, embeddings, strict=True):
            source = await sources.create(conn, SourceCreate(kind="text", title=text))
            await sources.add_version(
                conn,
                source.id,
                text,
                [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
                embeddings=[embedding],
            )
        await conn.commit()
        assert (await vectors.nearest(conn, english_query, 1))[0].chunk.text_content == texts[0]
        assert (await vectors.nearest(conn, chinese_query, 1))[0].chunk.text_content == texts[1]
        fragment, binds = embedder.query_sql("Taiwan")
        assert (
            len(
                present(await one(conn, f"select {fragment} embedding from dual", binds))[
                    "embedding"
                ]
            )
            == 384
        )
        diagnosis = await lifecycle.check(conn)
        assert all(diagnosis.checks.values())
        measured = await stats.get(conn)
        assert models.MODEL_NAME in measured.models
        assert measured.bytes_by_category["models"] > 100_000_000
        # Oracle Text must find both languages after commit, including a Chinese bigram.
        for term in ("台灣", "database"):
            found = await rows(
                conn, "select id from chunks where contains(text_content,:q)>0", {"q": term}
            )
            assert found
    with pytest.warns(InputTruncatedWarning):
        prepared = embedder.prepare("繁體😀" * 500)
    assert prepared == "passage: " + "繁體😀" * 500
    with pytest.warns(InputTruncatedWarning):
        batch = await embedder.embed_documents(["中" * 2000, "短文"])
    assert batch.truncation_flags == (True, False)
    assert len(batch) == 2 and all(len(vector) == 384 for vector in batch)


def test_hash_guard(tmp_path: Path) -> None:
    path = tmp_path / "wrong.onnx"
    path.write_bytes(b"wrong model")
    with pytest.raises(ValueError, match="SHA-256"):
        models.verify_file(path)
