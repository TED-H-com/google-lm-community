"""Provider-free Oracle evidence for short Han facts in CSV cells."""

import asyncio
import csv
import io
import json
import os
from pathlib import Path

import pytest
from archive_support import fake_profiles, run_worker
from conftest import Sandbox

from glm.answer.prompt import payload
from glm.answer.service import Answers, Prepared
from glm.answer.types import MessageRequest
from glm.db.lifecycle import initialize
from glm.db.sql import Connection, identifier, rows, transaction
from glm.dto import SourceCreate, SourcePatch
from glm.ingest import language_refresh
from glm.ingest import service as ingest
from glm.ingest.planning_language import MARKER, language_signals
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profile
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import SearchRequest
from glm.store import ingestion, retrieval, sources, vectors


@pytest.mark.onnx
async def test_short_table_facts(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GLM_ANSWER_BILINGUAL_PREVIEW", "true")
    reg, slug = raw_db.registry, raw_db.slug
    await initialize(reg, slug, "Selected bilingual CSV probe", "oracle_onnx")
    decoy = (
        "The inventory checks the storage cabinet during each inspection, "
        "but this checklist does not describe its color or appearance."
    )
    cases = [
        (
            "short-code",
            "What color is the storage cabinet marked AX-417?",
            "標有 AX-417 的置物櫃是什麼顏色？",
            "置物櫃 AX-417 的櫃門是深紫色。",
        ),
        (
            "short-no-code",
            "What color is the storage cabinet?",
            "置物櫃是什麼顏色？",
            "置物櫃的櫃門是深紫色。",
        ),
        (
            "long-code",
            "What color is the storage cabinet marked AX-417?",
            "標有 AX-417 的置物櫃是什麼顏色？",
            "置物櫃 AX-417 的櫃門在最近一次維修後漆成深紫色。",
        ),
        (
            "short-label",
            "What color is the storage cabinet?",
            "置物櫃是什麼顏色？",
            "置物櫃 AX-417 保養日期。",
        ),
    ]
    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={question: translated for _, question, translated, _ in cases})
    monkeypatch.setattr(profiles, "build", lambda _: model)
    answers = Answers(reg, profiles=profiles)

    async def add_csv(label: str, decoy: str, tail: list[str]) -> str:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(["Item", "Details"])
        for index in range(60):
            writer.writerow([str(index), (decoy + " ") * 3])
        writer.writerow(tail)
        async with reg.connection(slug) as conn, transaction(conn):
            created = await ingest.create(
                conn,
                SourceCreate(
                    kind="file",
                    title=label,
                    media_type="text/csv",
                    metadata={"filename": label + ".csv"},
                ),
                stream.getvalue().encode(),
            )
            return created["source"]["id"]

    async def current_vectors(conn: Connection, source_id: str) -> dict[str, bytes]:
        active = await vectors.active(conn)
        values = await rows(
            conn,
            f"""select v.chunk_id,v.embedding from {identifier(active.table_name)} v
              join chunks c on c.id=v.chunk_id where c.source_id=:id""",
            {"id": source_id},
        )
        return {row["chunk_id"]: row["embedding"].tobytes() for row in values}

    evidence = []
    for label, question, translated, fact in cases:
        source_id = await add_csv(label, decoy, [decoy, fact])
        await run_worker(reg)
        async with reg.connection(slug) as conn:
            source = await ingestion.version(conn, source_id, 1)
            text = source["text_content"]
            summary = await retrieval.source_languages(
                conn, SearchRequest(query=question, source_ids=[source_id]), bilingual_preview=True
            )
        expected = text.index(fact)
        prepared = Prepared(
            slug,
            "",
            MessageRequest(content=question, source_ids=[source_id], context_mode="retrieval"),
            "fake",
            Profile(provider="fake"),
            {},
            auto_title=False,
        )
        refreshed = None
        if label in {"short-no-code", "short-label"}:
            expected_mixed = label == "short-no-code"
            async with reg.connection(slug) as conn, transaction(conn):
                stored = await sources.get(conn, source_id)
                assert stored is not None and stored.metadata[MARKER] is expected_mixed
                legacy = dict(stored.metadata)
                del legacy[MARKER]
                legacy["planning_mixed_prose_v2"] = not expected_mixed
                legacy["planning_mixed_prose_v1"] = expected_mixed  # older signal disagrees
                await sources.update(conn, source_id, SourcePatch(metadata=legacy))
                chunks = await ingestion.chunk_page(conn, source_id, 1, 200, None)
                before_vectors = await current_vectors(conn, source_id)
                assert before_vectors

            model.calls.clear()
            legacy_plan = await answers.plan(prepared, [])
            assert len(model.calls) == (0 if expected_mixed else 1)
            if expected_mixed:
                assert legacy_plan.reason == "sources_match_question_language"
            refreshed = await language_refresh.refresh(reg, slug, source_id)
            assert refreshed == {
                "source_id": source_id,
                "version": 1,
                "status": "updated",
                "mixed_prose": expected_mixed,
            }
            async with reg.connection(slug) as conn:
                assert await ingestion.version(conn, source_id, 1) == source
                assert await ingestion.chunk_page(conn, source_id, 1, 200, None) == chunks
                assert await current_vectors(conn, source_id) == before_vectors
                updated = await sources.get(conn, source_id)
                assert updated is not None
                assert updated.metadata[MARKER] is expected_mixed
                assert updated.metadata["planning_mixed_prose_v2"] is not expected_mixed
            assert (await language_refresh.refresh(reg, slug, source_id))[
                "status"
            ] == "already_current"

        model.calls.clear()
        normal = await answers.plan(prepared, [])
        lane = {}
        for name, plan in {
            "original": SearchPlan(query=question),
            "normal": normal,
            "supplied": SearchPlan(query=question, translation=translated),
        }.items():
            mode, chosen, _ = await answers.context(prepared, plan)
            assert mode == "retrieval" and all(hit.source.id == source_id for hit in chosen)
            wire = json.loads(payload(question, chosen))["passages"]
            ranges = [
                [hit.chunk.version, hit.chunk.char_start, hit.chunk.char_end]
                for hit, passage in zip(chosen, wire, strict=True)
                if fact in passage["citation_target"]
            ]
            for version, start, end in ranges:
                assert version == 1 and start <= expected < expected + len(fact) <= end
            lane[name] = ranges
        assert len(model.calls) == (0 if label == "short-label" else 1)
        if label == "short-no-code":
            assert not lane["original"] and lane["normal"]
            assert lane["normal"] == lane["supplied"]
        evidence.append(
            {
                "case": label,
                "han_letters": sum("\u4e00" <= char <= "\u9fff" for char in fact),
                "language_signals": language_signals(text),
                "source_language_counts": summary,
                "fast_calls": len(model.calls),
                "planning_reason": normal.reason,
                "refresh": refreshed,
                "ranges": lane,
            }
        )
    out = Path(os.environ.get("GLM_CSV_EVIDENCE", tmp_path / "evidence.json"))
    data = json.dumps(evidence, indent=2, ensure_ascii=False)
    await asyncio.to_thread(out.write_text, data, encoding="utf-8")
    print(data)
