"""Oracle diagnostic of first-turn Fast planning after selecting a bilingual source."""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from archive_support import fake_profiles, run_worker
from conftest import Sandbox

from glm.answer.prompt import payload
from glm.answer.service import Answers, Prepared
from glm.answer.types import MessageRequest
from glm.db.lifecycle import initialize
from glm.db.sql import Connection, identifier, one, transaction
from glm.db.sql import rows as db_rows
from glm.dto import SourceCreate, SourcePatch
from glm.ingest import language_refresh
from glm.ingest import service as ingest
from glm.ingest.planning_language import MARKER
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profile
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import SearchRequest
from glm.store import ingestion, retrieval, sources, vectors


@pytest.mark.onnx
async def test_selected_source_language(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GLM_ANSWER_BILINGUAL_PREVIEW", "true")
    reg, slug = raw_db.registry, raw_db.slug
    await initialize(reg, slug, "Selected source language probe", "oracle_onnx")
    q_en = "Where is the first-aid kit stored?"
    t_zh = "救援藥箱存放在哪裡？"
    q_zh = "年度設備稽核的存取密碼放在哪裡？"
    t_en = "Where is the access passphrase for the annual equipment audit kept?"
    zh_gold = "救援藥箱存放在北碼頭第三座藍色櫃內。"
    en_gold = "The annual equipment audit access passphrase is in the east annex lockbox."
    en_distraction = (
        "The first-aid kit is listed in the routine maintenance guide. Inspect supplies, "
        "count each item, and record where it is stored in the weekly checklist. "
    )
    zh_distraction = "請核對年度設備稽核的存取密碼、版本與負責人。每週重複作業並將結果逐項登記。"
    en_body = "\n\n".join(f"## Checklist {i}\n\n{en_distraction * 8}" for i in range(26))
    zh_body = "\n\n".join(f"## 檢查清單 {i}\n\n{zh_distraction * 16}" for i in range(26))

    async def add(title: str, text: str) -> str:
        async with reg.connection(slug) as conn, transaction(conn):
            created = await ingest.create(
                conn,
                SourceCreate(kind="note", title=title, media_type="text/markdown"),
                text.encode(),
            )
            return created["source"]["id"]

    en_id = await add("Maintenance", en_body + "\n\n## 位置附錄\n\n" + zh_gold)
    zh_id = await add("稽核", zh_body + "\n\n## Storage appendix\n\n" + en_gold)
    control = await add("Monolingual control", "An English-only notebook sample.")
    await run_worker(reg)

    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={q_en: t_zh, q_zh: t_en})
    monkeypatch.setattr(profiles, "build", lambda _: model)
    answers = Answers(reg, profiles=profiles)
    answers.planner.cache_seconds = 300.0

    def prep(question: str, source_ids: list[str] | None) -> Prepared:
        request = MessageRequest(content=question, source_ids=source_ids, context_mode="retrieval")
        return Prepared(slug, "", request, "fake", Profile(provider="fake"), {}, auto_title=False)

    async def selected(prepared: Prepared, plan: SearchPlan, fact: str, source: str) -> dict:
        mode, chosen, trace = await answers.context(prepared, plan)
        assert mode == "retrieval"
        assert [hit.chunk.id for hit in chosen] == trace["passage_ids"]
        passages = json.loads(payload(prepared.request.content, chosen))["passages"]
        relevant = [
            [hit.chunk.version, hit.chunk.char_start, hit.chunk.char_end]
            for hit, wire in zip(chosen, passages, strict=True)
            if hit.source.id == source and fact in wire["citation_target"]
        ]
        return {"chosen": len(chosen), "gold_writer_ranges": relevant}

    rows = []
    for q, translation, fact, source in [
        (q_en, t_zh, zh_gold, en_id),
        (q_zh, t_en, en_gold, zh_id),
    ]:
        async with reg.connection(slug) as conn:
            stored = await ingestion.version(conn, source, 1)
            assert stored and fact in stored["text_content"]
            offset = stored["text_content"].index(fact)
            summary = await retrieval.source_languages(
                conn, SearchRequest(query=q, source_ids=[source]), bilingual_preview=True
            )
        prepared = prep(q, [source])
        model.calls.clear()
        normal = await answers.plan(prepared, [])
        assert summary == {"total": 1, "chinese": 0, "non_chinese": 0}
        assert normal.status == "expanded" and normal.translation == translation
        assert len(model.calls) == 1
        original = await selected(prepared, SearchPlan(query=q), fact, source)
        normal_result = await selected(prepared, normal, fact, source)
        assert not original["gold_writer_ranges"]
        assert normal_result["gold_writer_ranges"]
        translated = await selected(
            prepared, SearchPlan(query=q, translation=translation), fact, source
        )
        assert translated == normal_result
        model.calls.clear()
        all_sources = await answers.plan(prep(q, None), [])
        assert all_sources.status == "expanded" and all_sources.translation == translation
        assert len(model.calls) == 1
        for result in (original, translated):
            for version, start, end in result["gold_writer_ranges"]:
                assert version == 1 and start <= offset < offset + len(fact) <= end
        rows.append(
            {
                "direction": "en-zh" if source == en_id else "zh-en",
                "source_language_counts": summary,
                "stored_gold_range": [offset, offset + len(fact)],
                "selected_plan_reason": normal.reason,
                "selected_fast_calls": 1,
                "all_sources_fast_calls": len(model.calls),
                "original": original,
                "normal": normal_result,
                "supplied": translated,
            }
        )
    model.calls.clear()
    same = await answers.plan(prep(q_en, [control]), [])
    assert same.reason == "sources_match_question_language" and not model.calls

    async def vector_snapshot(conn: Connection, source_id: str) -> dict[str, bytes]:
        active = await vectors.active(conn)
        entries = await db_rows(
            conn,
            f"""select v.chunk_id,v.embedding from {identifier(active.table_name)} v
              join chunks c on c.id=v.chunk_id where c.source_id=:id""",
            {"id": source_id},
        )
        return {entry["chunk_id"]: entry["embedding"].tobytes() for entry in entries}

    # Simulate a pre-feature source with only its old whole-document ratio.
    section_request = SearchRequest(query=q_en, source_ids=[en_id])
    async with reg.connection(slug) as conn, transaction(conn):
        source = await sources.get(conn, en_id)
        assert source is not None and source.metadata[MARKER] is True
        old_metadata = dict(source.metadata)
        del old_metadata[MARKER]
        await sources.update(conn, en_id, SourcePatch(metadata=old_metadata))
        legacy = await retrieval.source_languages(conn, section_request, bilingual_preview=True)
        assert legacy == {"total": 1, "chinese": 0, "non_chinese": 1}
        before = await ingestion.version(conn, en_id, 1)
        before_chunks = await ingestion.chunk_page(conn, en_id, 1, 200, None)
        before_vectors = await vector_snapshot(conn, en_id)
        assert before_vectors
        before_jobs = await one(conn, "select count(*) n from jobs")
    with monkeypatch.context() as patch:
        patch.setattr(language_refresh, "_MAX_CHARS", 1)
        limited = await language_refresh.refresh(reg, slug, en_id)
        assert limited == {"source_id": en_id, "version": 1, "status": "too_large", "max_chars": 1}

    async def refresh_from_cli(source_id: str) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GLM_TEST_ADMIN_")}
        env["GLM_DATABASES_FILE"] = str(raw_db.path)
        process = await asyncio.create_subprocess_exec(
            str(Path(sys.executable).with_name("glm")),
            "source",
            "refresh-language",
            slug,
            source_id,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 20)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, stderr.decode()
        return json.loads(stdout)

    updated = await refresh_from_cli(en_id)
    assert updated == {
        "source_id": en_id,
        "version": 1,
        "status": "updated",
        "mixed_prose": True,
    }
    assert (await refresh_from_cli(en_id))["status"] == "already_current"
    async with reg.connection(slug) as conn:
        source = await sources.get(conn, en_id)
        assert source is not None and source.metadata[MARKER] is True
        assert source.current_version == 1
        assert await ingestion.version(conn, en_id, 1) == before
        assert await ingestion.chunk_page(conn, en_id, 1, 200, None) == before_chunks
        assert await vector_snapshot(conn, en_id) == before_vectors
        assert await one(conn, "select count(*) n from jobs") == before_jobs
        assert await retrieval.source_languages(conn, section_request, bilingual_preview=True) == {
            "total": 1,
            "chinese": 0,
            "non_chinese": 0,
        }
    after_reprocess = await answers.plan(prep(q_en, [en_id]), [])
    assert after_reprocess.status == "expanded" and len(model.calls) == 1
    assert (await selected(prep(q_en, [en_id]), after_reprocess, zh_gold, en_id))[
        "gold_writer_ranges"
    ]
    model.calls.clear()

    async with reg.connection(slug) as conn, transaction(conn):
        await ingestion.patch(conn, en_id, SourcePatch(enabled=False))
    async with reg.connection(slug) as conn:
        assert await retrieval.source_languages(conn, section_request, bilingual_preview=True) == {
            "total": 0,
            "chinese": 0,
            "non_chinese": 0,
        }
    assert (await language_refresh.refresh(reg, slug, en_id))["status"] == "disabled"
    disabled = await answers.plan(prep(q_en, [en_id]), [])
    assert disabled.reason == "sources_match_question_language" and not model.calls
    async with reg.connection(slug) as conn, transaction(conn):
        await ingestion.patch(conn, en_id, SourcePatch(enabled=True))
    assert (await answers.plan(prep(q_en, [en_id]), [])).status == "expanded"
    assert len(model.calls) == 1
    model.calls.clear()

    # Editing the current version to English-only must clear the stored flag.
    async with reg.connection(slug) as conn, transaction(conn):
        await ingest.edit(conn, en_id, en_body, None, "user:test")
    await run_worker(reg)
    after_edit = await answers.plan(prep(q_en, [en_id]), [])
    assert after_edit.reason == "sources_match_question_language" and not model.calls
    # Deliberately commit a newer version while the legacy calculation is paused.
    async with reg.connection(slug) as conn, transaction(conn):
        pending = await sources.get(conn, zh_id)
        assert pending is not None
        old = dict(pending.metadata)
        del old[MARKER]
        await sources.update(conn, zh_id, SourcePatch(metadata=old))
    entered, release = threading.Event(), threading.Event()
    language_signals = language_refresh.language_signals

    def pause(text: str) -> tuple[float | None, bool]:
        entered.set()
        if not release.wait(30):
            raise TimeoutError("Unreleased language classification test barrier")
        return language_signals(text)

    with monkeypatch.context() as patch:
        patch.setattr(language_refresh, "language_signals", pause)
        refresh_task = asyncio.create_task(language_refresh.refresh(reg, slug, zh_id))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            async with reg.connection(slug) as conn, transaction(conn):
                await ingest.edit(conn, zh_id, zh_body, None, "user:test")
            await run_worker(reg)
        finally:
            release.set()
            raced = await asyncio.wait_for(refresh_task, 15)
    assert raced == {"source_id": zh_id, "version": 1, "status": "changed"}
    async with reg.connection(slug) as conn:
        current = await sources.get(conn, zh_id)
        assert current is not None and current.current_version == 2
        assert current.metadata[MARKER] is False

    out = Path(os.environ.get("GLM_FUSION_EVIDENCE", tmp_path / "evidence.json"))
    evidence = json.dumps(rows, indent=2)
    await asyncio.to_thread(out.write_text, evidence, encoding="utf-8")
    print(evidence)


def test_short_foreign_labels_do_not_mark_mixed_prose() -> None:
    from glm.ingest.planning_language import language_signals

    english = "This routine maintenance guide records an inspection and its date. " * 10
    assert language_signals(english + "\n\n地點：北碼頭")[1] is False
    assert language_signals(english + "\n\n救援藥箱存放在北碼頭第三座藍色櫃內。")[1] is True
    assert language_signals("12345!?") == (None, False)
