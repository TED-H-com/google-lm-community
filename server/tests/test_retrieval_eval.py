import json
from pathlib import Path

import pytest
from answer_data import PASSAGES, QUERIES, TRANSLATIONS, seed
from conftest import Sandbox

from glm.db.lifecycle import initialize
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.retrieve import search
from glm.retrieve.planning import SearchPlanner, identifier_only
from glm.retrieve.types import SearchRequest


def metrics(ranks: list[int | None]) -> dict:
    return {
        "recall@5": sum(r is not None and r <= 5 for r in ranks) / len(ranks),
        "recall@12": sum(r is not None and r <= 12 for r in ranks) / len(ranks),
        "MRR@40": sum(1 / r if r else 0 for r in ranks) / len(ranks),
        "misses@5": [q for (q, _), r in zip(QUERIES, ranks, strict=True) if not r or r > 5],
        "misses@12": [q for (q, _), r in zip(QUERIES, ranks, strict=True) if not r or r > 12],
    }


async def evaluate(db: Sandbox, records, planner: SearchPlanner, modes: list[str]) -> dict:
    ranks: dict[str, list[int | None]] = {mode: [] for mode in modes}
    for query, expected in QUERIES:
        for mode in modes:
            result = await search(
                db.registry,
                db.slug,
                SearchRequest.model_validate(
                    dict(
                        query=query,
                        k=40,
                        mode="hybrid" if mode == "expanded" else mode,
                        expand=mode == "expanded",
                    )
                ),
                planner=planner,
            )
            rank = next(
                (i for i, h in enumerate(result.hits, 1) if h.source.id == records[expected][0].id),
                None,
            )
            ranks[mode].append(rank)
            if result.planning:
                print("PLAN", json.dumps(result.planning, ensure_ascii=False), flush=True)
            if query in {"ORA-02014", "ORA-51962", "E7Q42 Atlas-Z9", "ZK908 QX-731"}:
                if mode != "vector":
                    assert rank is not None and rank <= 5, (mode, query, rank)
    values = {mode: metrics(values) for mode, values in ranks.items()}
    print("METRICS", json.dumps(values, ensure_ascii=False), flush=True)
    return values


@pytest.mark.onnx
async def test_labelled_bilingual_recall(raw_db: Sandbox, tmp_path: Path, monkeypatch) -> None:
    await initialize(raw_db.registry, raw_db.slug, "Bilingual evaluation", "oracle_onnx")
    records = await seed(raw_db.registry, raw_db.slug)
    path = tmp_path / "models.toml"
    path.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nfast="fake"\n')
    profiles = Profiles(ModelSettings(models_file=path))
    fake = FakeModel(translations=TRANSLATIONS)
    monkeypatch.setattr(profiles, "build", lambda profile: fake)
    values = await evaluate(
        raw_db,
        records,
        SearchPlanner(raw_db.registry, profiles),
        ["vector", "text", "hybrid", "expanded"],
    )
    for cutoff in ("recall@5", "recall@12"):
        assert values["hybrid"][cutoff] >= max(values[m][cutoff] for m in ("vector", "text"))
        assert values["expanded"][cutoff] >= values["hybrid"][cutoff]
    assert values["expanded"]["recall@5"] >= 0.9
    assert len(fake.calls) == sum(not identifier_only(q) for q, _ in QUERIES)
    assert len(PASSAGES) == 40
    from glm.embed.oracle import InputTruncatedWarning

    with pytest.warns(InputTruncatedWarning):
        long_result = await search(raw_db.registry, raw_db.slug, SearchRequest(query="研究" * 1000))
    assert long_result.hits
    symbols = await search(
        raw_db.registry, raw_db.slug, SearchRequest(query="😀 & | { }", mode="text")
    )
    assert symbols.mode == "text" and not symbols.hits
    hybrid_symbols = await search(
        raw_db.registry, raw_db.slug, SearchRequest(query="😀 & | { }", mode="hybrid")
    )
    assert hybrid_symbols.mode == "vector" and hybrid_symbols.hits
    assert "session_warmup_ms" in hybrid_symbols.timing_ms


@pytest.mark.live
@pytest.mark.onnx
async def test_live_codex_bilingual_recall(raw_db: Sandbox, tmp_path: Path) -> None:
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.codex]\nprovider="cli"\nrunner="codex"\n'
        'model="gpt-6-astra"\neffort="low"\n[defaults]\nfast="codex"\n'
    )
    profiles = Profiles(ModelSettings(models_file=path))
    # A requested live evaluation must fail clearly if unavailable, never silently skip.
    await profiles.resolve(slot="fast")
    await initialize(raw_db.registry, raw_db.slug, "Live bilingual evaluation", "oracle_onnx")
    records = await seed(raw_db.registry, raw_db.slug)
    await evaluate(
        raw_db,
        records,
        SearchPlanner(raw_db.registry, profiles),
        ["vector", "text", "hybrid", "expanded"],
    )
