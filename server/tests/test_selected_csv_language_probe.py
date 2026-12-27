"""Provider-free Oracle evidence for selected mixed-language CSV layouts."""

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
from glm.ingest.planning_language import MARKER
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profile
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import SearchRequest
from glm.store import ingestion, retrieval, sources, vectors


@pytest.mark.onnx
async def test_selected_csv_layouts(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GLM_ANSWER_BILINGUAL_PREVIEW", "true")
    reg, slug = raw_db.registry, raw_db.slug
    await initialize(reg, slug, "Selected bilingual CSV probe", "oracle_onnx")
    cases = [
        (
            "en-zh",
            "Where is the first-aid kit stored?",
            "救援藥箱存放在哪裡？",
            "救援藥箱存放在北碼頭第三座藍色櫃內。",
            "The weekly maintenance checklist records where the first-aid kit is stored, "
            "but it does not give its actual location or any cabinet identifier.",
            "地點",
        ),
        (
            "zh-en",
            "年度設備稽核的存取密碼放在哪裡？",
            "Where is the access passphrase for the annual equipment audit kept?",
            "The annual equipment audit access passphrase is in the east annex lockbox.",
            "例行檢查要求核對年度設備稽核的存取密碼、文件編號、設備登記、負責人和處理日期，"
            "並依流程在每週查核時填寫表格，但此列不記載密碼所在位置，也未提供可查閱的櫃位資訊。",
            "storage",
        ),
    ]
    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={question: translated for _, question, translated, *_ in cases})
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

    async def vector_bytes(conn: Connection, source_id: str) -> dict[str, bytes]:
        active = await vectors.active(conn)
        values = await rows(
            conn,
            f"""select v.chunk_id,v.embedding from {identifier(active.table_name)} v
              join chunks c on c.id=v.chunk_id where c.source_id=:id""",
            {"id": source_id},
        )
        return {row["chunk_id"]: row["embedding"].tobytes() for row in values}

    evidence = []
    for direction, question, translated, fact, decoy, short in cases:
        layouts = {
            "standalone": [fact, ""],
            "adjacent_cell": [decoy, fact],
            "quoted_newline": ["", decoy + "\n" + fact],
            "literal_pipe_short": [decoy + " | " + short, ""],
        }
        for layout, tail in layouts.items():
            source_id = await add_csv(f"{direction}-{layout}", decoy, tail)
            await run_worker(reg)
            async with reg.connection(slug) as conn:
                source = await ingestion.version(conn, source_id, 1)
                text = source["text_content"]
                summary = await retrieval.source_languages(
                    conn,
                    SearchRequest(query=question, source_ids=[source_id]),
                    bilingual_preview=True,
                )
            if layout == "literal_pipe_short":
                assert "\\| " + short in text
                assert fact not in text
            elif layout == "quoted_newline":
                assert "<br>" + fact in text
            else:
                assert fact in text
            expected = text.index(fact) if fact in text else None
            prepared = Prepared(
                slug,
                "",
                MessageRequest(content=question, source_ids=[source_id], context_mode="retrieval"),
                "fake",
                Profile(provider="fake"),
                {},
                auto_title=False,
            )
            if layout in {"adjacent_cell", "quoted_newline"}:
                async with reg.connection(slug) as conn, transaction(conn):
                    row = await sources.get(conn, source_id)
                    assert row is not None and row.metadata[MARKER] is True
                    old = dict(row.metadata)
                    del old[MARKER]
                    old["planning_mixed_prose_v1"] = False
                    await sources.update(conn, source_id, SourcePatch(metadata=old))
                    before_chunks = await ingestion.chunk_page(conn, source_id, 1, 200, None)
                    before_vectors = await vector_bytes(conn, source_id)
                    assert before_vectors
                model.calls.clear()
                legacy = await answers.plan(prepared, [])
                assert legacy.reason == "sources_match_question_language" and not model.calls
                refreshed = await language_refresh.refresh(reg, slug, source_id)
                assert refreshed == {
                    "source_id": source_id,
                    "version": 1,
                    "status": "updated",
                    "mixed_prose": True,
                }
                async with reg.connection(slug) as conn:
                    assert await ingestion.version(conn, source_id, 1) == source
                    current_chunks = await ingestion.chunk_page(conn, source_id, 1, 200, None)
                    assert current_chunks == before_chunks
                    assert await vector_bytes(conn, source_id) == before_vectors
                assert (await language_refresh.refresh(reg, slug, source_id))[
                    "status"
                ] == "already_current"

            model.calls.clear()
            normal = await answers.plan(prepared, [])
            call_count = len(model.calls)
            if layout == "literal_pipe_short":
                assert normal.reason == "sources_match_question_language" and call_count == 0
            else:
                assert normal.status == "expanded" and call_count == 1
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
                    assert expected is not None and version == 1
                    assert start <= expected < expected + len(fact) <= end
                    assert fact in text[start:end]
                lane[name] = {"writer_chunks": len(wire), "evidence_ranges": ranges}
            if layout != "literal_pipe_short":
                assert lane["normal"]["evidence_ranges"] == lane["supplied"]["evidence_ranges"]
                assert lane["normal"]["evidence_ranges"]
                if direction == "zh-en":
                    assert not lane["original"]["evidence_ranges"]
            evidence.append(
                {
                    "direction": direction,
                    "layout": layout,
                    "source_language_counts": summary,
                    "fast_calls": call_count,
                    "normal_status": normal.status,
                    "lanes": lane,
                }
            )
    out = Path(os.environ.get("GLM_CSV_EVIDENCE", tmp_path / "evidence.json"))
    data = json.dumps(evidence, indent=2)
    await asyncio.to_thread(out.write_text, data, encoding="utf-8")
    print(data)
