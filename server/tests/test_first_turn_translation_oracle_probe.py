"""Diagnostic: real loopback Fast versus supplied translations in Oracle."""

import asyncio
import csv
import io
import json
import os
from pathlib import Path

import pytest
from archive_support import run_worker
from conftest import Sandbox

from glm.answer.prompt import payload
from glm.answer.service import Answers, Prepared
from glm.answer.settings import AnswerSettings
from glm.answer.types import MessageRequest
from glm.db.lifecycle import initialize
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.llm.profiles import Profile, Profiles
from glm.llm.settings import ModelSettings
from glm.retrieve.planning import SearchPlan
from glm.store import ingestion


@pytest.mark.live
@pytest.mark.onnx
async def test_first_turn_translation_oracle(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    config = tmp_path / "models.toml"
    config.write_text(
        """
[profiles.local]
provider="openai_compat"
model="probe-qwen"
base_url="http://127.0.0.1:18080/v1"
[defaults]
fast="local"
""",
        encoding="utf-8",
    )
    profiles = Profiles(ModelSettings(models_file=config))
    settings = AnswerSettings()
    answers = Answers(reg, profiles=profiles, settings=settings)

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

    evidence = []
    for direction, question, translated, fact, decoy, _ in cases:
        source_id = await add_csv(direction, decoy, [decoy, fact])
        await run_worker(reg)
        async with reg.connection(slug) as conn:
            source = await ingestion.version(conn, source_id, 1)
            text = source["text_content"]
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
        lane = {}
        plans = {
            "original": SearchPlan(query=question),
            "supplied": SearchPlan(query=question, translation=translated),
        }
        arms = ("stock", "translate_only") if direction == "en-zh" else ("translate_only", "stock")
        for arm in arms:
            settings.answer_first_turn_translate_only = arm == "translate_only"
            plans[arm] = await answers.plan(prepared, [])
            lane[arm] = {
                "status": plans[arm].status,
                "reason": plans[arm].reason,
                "ms": plans[arm].timing_ms,
                "translation": plans[arm].translation,
            }

        for name, plan in plans.items():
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
                assert fact in text[start:end]
            lane.setdefault(name, {}).update(writer_chunks=len(wire), evidence_ranges=ranges)
        assert lane["supplied"]["evidence_ranges"]
        evidence.append({"direction": direction, "lanes": lane})
    out = Path(os.environ.get("GLM_CSV_EVIDENCE", tmp_path / "evidence.json"))
    data = json.dumps(evidence, indent=2, ensure_ascii=False)
    await asyncio.to_thread(out.write_text, data, encoding="utf-8")
    print(data)
