"""Supplied-translation Oracle control with no hosted model calls."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from conftest import Sandbox
from test_evaluate import _allow_loaded_evaluation

from glm import retrieve
from glm.answer.service import Answers, Prepared
from glm.answer.settings import AnswerSettings
from glm.answer.types import MessageRequest
from glm.db.lifecycle import initialize
from glm.evaluate.build import build, inventory
from glm.evaluate.dataset import Dataset
from glm.evaluate.scoring import locate, retrieval_score
from glm.llm.profiles import Profile
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import Hit, SearchRequest


@pytest.mark.onnx
async def test_supplied_translation_fusion(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GLM_ANSWER_BILINGUAL_PREVIEW", "true")
    reg, slug = raw_db.registry, raw_db.slug
    await initialize(reg, slug, "Bilingual fusion probe", "oracle_onnx")
    _allow_loaded_evaluation(raw_db)
    ds = Dataset()
    await build(reg, slug, ds)
    inv = await inventory(reg, slug, ds)
    questions = ds.select(category="cross-en-zh,cross-zh-en")
    assert len(questions) == 32
    calls: list[tuple[list[list[Hit]], list[Hit], int]] = []
    fuse = retrieve.fuse

    def observe(lists: list[list[Hit]], queries: list[str], k: int) -> list[Hit]:
        result = fuse(lists, queries, k)
        calls.append((lists, result, k))
        return result

    monkeypatch.setattr(retrieve, "fuse", observe)
    answers = Answers(reg, settings=AnswerSettings(answer_search_k=12))

    def measure(gold: list[dict], hits: list[Hit]) -> list[int | None]:
        return retrieval_score(gold, hits)["gold_ranks"]

    def observed(gold: list[dict]) -> list[dict]:
        return [
            {
                "cutoff": k,
                "list_sizes": [len(part) for part in lists],
                "prefusion_k": max(50, k * 4),
                "original": measure(gold, lists[0]),
                "supplied_translation": measure(gold, lists[1]),
                "fused": measure(gold, result),
            }
            for lists, result, k in calls
        ]

    rows = []
    for q in questions:
        assert q.translation and not q.previous_turn
        gold = locate(q, inv)
        plan = SearchPlan(query=q.question, translation=q.translation)
        assert len(plan.queries) == 2

        calls.clear()
        benchmark = await retrieve.search(
            reg,
            slug,
            SearchRequest(query=q.question, k=20, include_derived=False),
            queries=plan.queries,
        )
        assert len(calls) == 1
        bench = observed(gold)[0]
        assert bench["fused"] == measure(gold, benchmark.hits)
        calls.clear()
        request = MessageRequest(content=q.question, context_mode="retrieval")
        prepared = Prepared(
            slug, "", request, "unused", Profile(provider="fake"), {}, auto_title=False
        )
        mode, chosen, trace = await answers.context(prepared, plan)
        assert mode == "retrieval" and len(calls) in (1, 2)
        assert [h.chunk.id for h in calls[0][1]] == [h["chunk_id"] for h in trace["hits"]]
        assert [h.chunk.id for h in chosen] == trace["passage_ids"]
        rows.append(
            {
                "id": q.id,
                "direction": q.category,
                "gold_items": len(gold),
                "benchmark_originals_only": bench,
                "answer_with_derived": observed(gold),
                "writer_selected": measure(gold, chosen),
            }
        )

    path = Path(os.environ.get("GLM_BROAD_FUSION_EVIDENCE", tmp_path / "evidence.json"))
    await asyncio.to_thread(path.write_text, json.dumps(rows, indent=2), encoding="utf-8")
    for lane in ("benchmark_originals_only", "answer_with_derived"):
        for direction in ("cross-en-zh", "cross-zh-en"):
            items = [row for row in rows if row["direction"] == direction]
            pre = [
                row[lane] if lane == "benchmark_originals_only" else row[lane][0] for row in items
            ]
            for label in ("original", "supplied_translation", "fused"):
                found = sum(any(v is not None for v in p[label]) for p in pre)
                print(lane, direction, label, found)
            lost = sum(
                (a is not None or b is not None) and c is None
                for row in pre
                for a, b, c in zip(
                    row["original"], row["supplied_translation"], row["fused"], strict=True
                )
            )
            print(lane, direction, "gold_items_lost_in_final_cutoff", lost)
            if lane == "answer_with_derived":
                chosen = sum(any(r is not None for r in row["writer_selected"]) for row in items)
                print(lane, direction, "writer_selected", chosen)
                assert chosen == len(items) == 16
