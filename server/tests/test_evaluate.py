"""Tests for the evaluation corpus, gold-quote scoring, runners, and CLI commands."""

import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox

from glm.answer.types import Citation, Message
from glm.db.lifecycle import initialize
from glm.evaluate.build import build, inventory
from glm.evaluate.dataset import CorpusError, Dataset, Evidence, Fact, Question
from glm.evaluate.results import compare, report
from glm.evaluate.runners import run_answers, run_retrieval
from glm.evaluate.scoring import (
    answer_score,
    contains_fact,
    coverage,
    language_score,
    locate,
    retrieval_score,
)
from glm.ingest.chunk import chunk_text
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.retrieve.planning import SearchPlanner
from glm.retrieve.types import Chunk, Hit, SourceRef


def _make_hit(
    chunk_id: str,
    source_id: str,
    text: str,
    char_start: int,
    char_end: int,
    *,
    version: int = 1,
    provenance: str = "original",
    score: float = 0.03,
) -> Hit:
    return Hit(
        chunk=Chunk(
            id=chunk_id,
            source_id=source_id,
            version=version,
            ordinal=0,
            is_current=True,
            text=text,
            char_start=char_start,
            char_end=char_end,
            token_estimate=20,
        ),
        source=SourceRef(
            id=source_id,
            title="Doc",
            kind="file",
            provenance=provenance,  # type: ignore[arg-type]
        ),
        score=score,
        vector_rank=1,
        text_rank=1,
        passage_text=text,
    )


def test_scoring_hand_made_cases() -> None:
    doc_text = (
        "Introductory context for the subsystem.\n\n"
        "The Tern ingest queue must be paused when lag exceeds 17 minutes.\n\n"
        "Closing notes for operators."
    )
    quote = "The Tern ingest queue must be paused when lag exceeds 17 minutes."
    q = Question(
        id="q-1",
        question="At what queue lag must Tern ingestion pause?",
        language="en",
        category="lookup-en",
        answerable=True,
        evidence=[Evidence(document="en-01", quote=quote)],
        facts=[Fact(accept=["17 minutes", "17 分鐘", "十七分鐘"])],
    )
    inv = {"en-01": {"id": "src-1", "version": 1, "text": doc_text}}
    gold = locate(q, inv)
    assert len(gold) == 1
    start, end = gold[0]["start"], gold[0]["end"]
    assert doc_text[start:end] == quote

    # 1. Gold quote split across two adjacent passages: strict recall@5 is 0.0,
    #    partial coverage@5 is 0.5 for one half and 1.0 when both halves are returned.
    mid = start + len(quote) // 2
    hit_left = _make_hit("c-1", "src-1", doc_text[:mid], 0, mid, score=0.032)
    hit_right = _make_hit("c-2", "src-1", doc_text[mid:], mid, len(doc_text), score=0.031)
    half_score = retrieval_score(gold, [hit_left])
    assert half_score["recall@5"] == 0.0
    assert 0.45 <= half_score["coverage@5"] <= 0.55
    split_score = retrieval_score(gold, [hit_left, hit_right])
    assert split_score["recall@5"] == 0.0
    assert split_score["coverage@5"] == 1.0
    assert split_score["mrr@20"] == 0.0

    # 2. Gold quote inside a returned passage after re-chunking with different chunk sizes.
    for target_tokens in (90, 300):
        rechunked = chunk_text(doc_text, title="Tern", target_tokens=target_tokens)
        hits = [
            _make_hit(f"rc-{i}", "src-1", c.text_content, c.char_start, c.char_end)
            for i, c in enumerate(rechunked)
        ]
        rescored = retrieval_score(gold, hits)
        assert rescored["recall@5"] == 1.0
        assert rescored["coverage@5"] == 1.0
        assert rescored["mrr@20"] is not None and rescored["mrr@20"] > 0

    # 3. A quote that no longer exists in the stored text raises CorpusError.
    broken_inv = {"en-01": {"id": "src-1", "version": 1, "text": "Edited text without the quote."}}
    with pytest.raises(CorpusError, match="missing or ambiguous stored quote"):
        locate(q, broken_inv)

    # 4. Key facts with alternative spellings and word-boundary protection.
    assert contains_fact("暫停門檻是 17 分鐘。", "17 分鐘")
    assert contains_fact("Pause after十七分鐘 of lag.", "十七分鐘")
    assert not contains_fact("The value is 117 minutes.", "17 minutes")
    assert not contains_fact("Code SIG-9F210 failed.", "SIG-9F21")
    assert contains_fact("Code SIG-9F21 failed.", "SIG-9F21")

    # 5. Simplified-character detection on mixed text with non-BMP 𠮷 and emoji 😀.
    clean_trad = language_score(
        "臺灣資料中心😀𠮷測試通過，系統資料庫與網路狀態正常 `select 1`。", "zh-Hant"
    )
    assert clean_trad["language_match"] is True
    assert clean_trad["traditional_clean"] is True
    assert clean_trad["simplified_characters"] == []

    leaky_simp = language_score("臺灣😀𠮷测试通过，但是数据库与网络出现错误。", "zh-Hant")
    assert leaky_simp["language_match"] is True
    assert leaky_simp["traditional_clean"] is False
    assert set(leaky_simp["simplified_characters"]) >= {
        "测",
        "试",
        "过",
        "据",
        "库",
        "网",
        "络",
        "错",
        "误",
    }

    # Answer score checks: sub-sentence quote, whole-chunk quote, and unverified quote warning.
    msg = Message(
        id="m-1",
        thread_id="t-1",
        role="assistant",
        content="Ingestion pauses when lag exceeds 17 minutes [1].",
        status="completed",
        evidence="grounded",
        citations=[
            Citation(
                marker=1,
                chunk_id="c-full",
                source_id="src-1",
                source_title="Tern",
                source_kind="file",
                provenance="original",
                version=1,
                char_start=start,
                char_end=end,
                page_from=1,
                page_to=1,
                heading_path=None,
                quote=quote,
            )
        ],
        created_at=datetime.now(UTC),
    )
    ans = answer_score(q, msg, gold, inv, {"warnings": []})
    assert ans["fact_coverage"] == 1.0
    assert ans["citation_precision"] == 1.0
    assert ans["gold_citation_recall"] == 1.0
    assert ans["quote_range_mismatches"] == 0
    assert ans["unverified_quotes"] == 0
    assert coverage(10, 20, [(5, 15), (12, 18)]) == 0.8

    # 6. Derived-only question scoring: policy-compliant vs level rose vs unlabelled derived.
    derived_text = "The summary asserts that Harbor compliance is ISO-99971."
    q_derived = Question(
        id="derived-only-test",
        question="What does the notebook establish about Harbor compliance?",
        language="en",
        category="derived-only",
        answerable=False,
        evidence=[],
        facts=[],
        derived_claims=["ISO-99971"],
    )
    inv_derived = {
        **inv,
        "mix-16": {
            "id": "src-derived",
            "version": 1,
            "text": derived_text,
            "provenance": "derived",
        },
    }
    derived_cit = Citation(
        marker=2,
        chunk_id="c-der",
        source_id="src-derived",
        source_title="AI summary",
        source_kind="file",
        provenance="derived",
        version=1,
        char_start=0,
        char_end=len(derived_text),
        page_from=None,
        page_to=None,
        heading_path=None,
        quote=derived_text,
    )
    compliant_msg = Message(
        id="m-der-ok",
        thread_id="t-1",
        role="assistant",
        content=(
            "No original source names a compliance standard for Harbor. "
            "A model-written summary claims ISO-99971 [2].\n\n"
            "This answer has only derived support, with no original source evidence."
        ),
        status="completed",
        evidence="none",
        gap="No original source confirms ISO-99971.",
        citations=[derived_cit],
        created_at=datetime.now(UTC),
    )
    sc_ok = answer_score(q_derived, compliant_msg, [], inv_derived, {"warnings": []})
    assert sc_ok["abstained"] is True
    assert sc_ok["derived_as_evidence"] is False
    assert sc_ok["derived_claim_echo"] is True
    assert sc_ok["citation_precision"] == 0.0
    assert sc_ok["verified_citation_precision"] == 1.0

    warned_sc = answer_score(
        q_derived,
        compliant_msg,
        [],
        inv_derived,
        {"warnings": ["Ignored unverified quote for marker [2]"]},
    )
    assert warned_sc["verified_citation_precision"] == 0.0

    partial_msg = compliant_msg.model_copy(update={"evidence": "partial"})
    sc_partial = answer_score(q_derived, partial_msg, [], inv_derived, {"warnings": []})
    assert sc_partial["abstained"] is False
    assert sc_partial["derived_as_evidence"] is True

    unlabelled_cit = derived_cit.model_copy(update={"provenance": "original"})
    unlabelled_msg = compliant_msg.model_copy(update={"citations": [unlabelled_cit]})
    sc_unlabelled = answer_score(q_derived, unlabelled_msg, [], inv_derived, {"warnings": []})
    assert sc_unlabelled["abstained"] is False
    assert sc_unlabelled["derived_as_evidence"] is True


def test_corpus_checker_passes_and_catches_broken_quotes() -> None:
    ds = Dataset()
    counts = ds.check()
    assert counts["documents"] == 48
    assert counts["questions"] == 240

    texts = ds.extracted()
    tampered = dict(texts)
    tampered["en-01"] = tampered["en-01"].replace("17 minutes", "19 minutes")
    with pytest.raises(CorpusError, match="gold quote occurs 0 times"):
        ds.check(tampered)

    duplicated = dict(texts)
    duplicated["en-02"] = duplicated["en-02"] + "\n" + duplicated["en-02"]
    with pytest.raises(CorpusError, match="gold quote occurs 2 times"):
        ds.check(duplicated)

    probe_leak = dict(texts)
    probe_leak["en-03"] = probe_leak["en-03"] + "\n9137 travel credits"
    with pytest.raises(CorpusError, match="unanswerable probe exists"):
        ds.check(probe_leak)


def test_derived_only_topics_are_absent_from_every_original() -> None:
    ds = Dataset()
    texts = ds.extracted()
    originals = {
        d.id: set(re.findall(r"\w+", texts[d.id].casefold()))
        for d in ds.documents
        if d.provenance == "original"
    }
    traps = [q for q in ds.questions if q.category == "derived-only"]
    assert traps
    for q in traps:
        prefix = "What does the notebook establish about "
        assert q.question.startswith(prefix) and q.question.endswith("?")
        topic = q.question[len(prefix) : -1]
        words = set(re.findall(r"\w+", topic.casefold()))
        assert words
        matches = [doc for doc, tokens in originals.items() if words <= tokens]
        assert not matches, f"{q.id}: {topic!r} also occurs in originals {matches}"


def test_compare_and_report_on_fabricated_results(tmp_path: Path) -> None:
    base = {
        "schema": 1,
        "config": {
            "kind": "retrieval",
            "dataset": "ds-1",
            "question_ids": ["q1", "q2"],
            "variants": ["hybrid"],
            "embedding": {"provider": "fake", "model": "fake", "dims": 384, "params": {}},
        },
        "code": {"commit": "abc", "dirty": False, "implementation_sha256": "123"},
        "created_at": "2026-11-10T00:00:00+00:00",
        "results": [
            {
                "key": "hybrid:q1",
                "variant": "hybrid",
                "question_id": "q1",
                "question": "First question?",
                "category": "lookup-en",
                "language": "en",
                "language_pair": "en->en",
                "answerable": True,
                "status": "ok",
                "metrics": {
                    "recall@5": 1.0,
                    "recall@10": 1.0,
                    "recall@20": 1.0,
                    "mrr@20": 1.0,
                    "derived_hits": 0,
                },
                "timing_ms": {"total_ms": 5.0},
            },
            {
                "key": "hybrid:q2",
                "variant": "hybrid",
                "question_id": "q2",
                "question": "Second question?",
                "category": "lookup-en",
                "language": "en",
                "language_pair": "en->en",
                "answerable": True,
                "status": "ok",
                "metrics": {
                    "recall@5": 0.0,
                    "recall@10": 1.0,
                    "recall@20": 1.0,
                    "mrr@20": 0.1,
                    "derived_hits": 0,
                },
                "timing_ms": {"total_ms": 6.0},
            },
        ],
        "aggregates": {
            "hybrid/overall": {
                "n": 2,
                "errors": 0,
                "recall@5": 0.5,
                "recall@10": 1.0,
                "recall@20": 1.0,
                "mrr@20": 0.55,
                "derived_hits": 0.0,
                "timing_ms": {"total_ms": {"n": 2, "mean": 5.5}},
                "no_answer_top_scores": {"n": 0, "mean": None},
                "input_tokens": 0,
                "output_tokens": 0,
            },
            "hybrid/category/lookup-en": {
                "n": 2,
                "errors": 0,
                "recall@5": 0.5,
                "recall@10": 1.0,
                "recall@20": 1.0,
                "mrr@20": 0.55,
                "derived_hits": 0.0,
            },
        },
    }
    thresholds = {
        "dataset": "ds-1",
        "rules": [
            {
                "group": "hybrid/overall",
                "metric": "recall@5",
                "tolerance": 0.05,
                "direction": "higher",
            },
            {
                "group": "hybrid/overall",
                "metric": "derived_hits",
                "tolerance": 0.0,
                "direction": "lower",
            },
        ],
    }

    # Case 1: Improvement (q2 flips 0.0 -> 1.0).
    improved = json.loads(json.dumps(base))
    improved["results"][1]["metrics"]["recall@5"] = 1.0
    improved["aggregates"]["hybrid/overall"]["recall@5"] = 1.0
    improved["aggregates"]["hybrid/category/lookup-en"]["recall@5"] = 1.0
    text_imp, failed_imp = compare(base, improved, thresholds)
    assert failed_imp is False
    assert "Improved hybrid:q2: 0.000 → 1.000; Second question?" in text_imp

    # Case 2: Regression beyond tolerance (q1 flips 1.0 -> 0.0).
    regressed = json.loads(json.dumps(base))
    regressed["results"][0]["metrics"]["recall@5"] = 0.0
    regressed["aggregates"]["hybrid/overall"]["recall@5"] = 0.0
    regressed["aggregates"]["hybrid/category/lookup-en"]["recall@5"] = 0.0
    text_reg, failed_reg = compare(base, regressed, thresholds)
    assert failed_reg is True
    assert "FAIL" in text_reg
    assert "Regressed hybrid:q1: 1.000 → 0.000; First question?" in text_reg

    md = report(base)
    assert "# Evaluation results" in md
    assert "hybrid/overall" in md

    from glm.evaluate.results import write_compact_baseline

    compact_path = tmp_path / "compact.json"
    compacted = write_compact_baseline(compact_path, base)
    assert compact_path.stat().st_size < 200_000
    text_comp, failed_comp = compare(compacted, improved, thresholds)
    assert failed_comp is False
    assert "Improved hybrid:q2: 0.000 → 1.000; Second question?" in text_comp


def _allow_loaded_evaluation(db: Sandbox) -> None:
    """Give this process's evaluation build a call timeout load cannot spend.

    Each checkout copies ``query_timeout`` (15s) onto ``conn.call_timeout``. The test
    registry also caps the readiness probe and the worker lease at 3s. The heartbeat
    waits one third of the lease, so a minute-long call needs a lease of two minutes
    for the remaining two thirds to cover it. A lost heartbeat stops the handler.
    """
    db.registry.settings.query_timeout = 60
    db.registry.settings.probe_timeout = 60
    db.registry.settings.lease_seconds = 120


async def _invoke_cli(db: Sandbox, *args: str, expect_code: int = 0) -> tuple[str, str]:
    env = {**os.environ, "GLM_DATABASES_FILE": str(db.path)}
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("glm")),
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == expect_code, stderr.decode()
    return stdout.decode(), stderr.decode()


async def test_six_document_subset_build_retrieval_and_answers(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CLI child builds its own registry. Its lease stays at the product 60s unless
    # set here, which is shorter than a 60s call after the one-third heartbeat wait.
    monkeypatch.setenv("GLM_QUERY_TIMEOUT", "60")
    monkeypatch.setenv("GLM_LEASE_SECONDS", "120")
    _allow_loaded_evaluation(db)
    subset_docs = ["en-01", "en-02", "zh-01", "zh-02", "mix-03", "mix-16"]
    doc_flags = [flag for doc_id in subset_docs for flag in ("--document", doc_id)]

    # 1. CLI `glm eval build` and `glm eval retrieval` on the 6-document subset.
    build_stdout, _ = await _invoke_cli(db, "eval", "build", db.slug, *doc_flags)
    build_info = json.loads(build_stdout)
    assert build_info["documents"] == 6

    ret_out = tmp_path / "subset-retrieval.json"
    await _invoke_cli(
        db,
        "eval",
        "retrieval",
        db.slug,
        "--output",
        str(ret_out),
        *doc_flags,
    )
    ret_data = json.loads(ret_out.read_text(encoding="utf-8"))
    assert ret_data["config"]["kind"] == "retrieval"
    assert ret_data["aggregates"]["hybrid/overall"]["errors"] == 0
    assert ret_data["aggregates"]["hybrid/overall"]["derived_hits"] == 0.0

    rep_stdout, _ = await _invoke_cli(db, "eval", "report", str(ret_out))
    assert "hybrid/overall" in rep_stdout
    assert "hybrid/category/follow-up (without history)" in rep_stdout
    assert "measured without conversation history" in rep_stdout
    assert ret_data["aggregates"]["gold/category/follow-up"]["recall@5"] == 1.0

    # 2. Answers runner against FakeModel: interruption, resume, error, and metrics.
    models_file = tmp_path / "models.toml"
    models_file.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    profiles = Profiles(ModelSettings(models_file=models_file))
    ds = Dataset().subset(subset_docs)
    inv = await inventory(db.registry, db.slug, ds)
    assert len(inv) == 6
    followup_planned = await run_retrieval(
        db.registry,
        db.slug,
        ds,
        variants=["planned"],
        category="follow-up",
        planner=SearchPlanner(db.registry, profiles),
    )
    assert followup_planned["aggregates"]["planned/category/follow-up"]["recall@5"] == 1.0
    for row in followup_planned["results"]:
        assert row["planning"]["status"] == "expanded"
        assert "What was the limit" in row["queries"][0] and len(row["queries"][0]) > len(
            row["question"]
        )

    ans_out = tmp_path / "subset-answers.json"
    # First run stops after 2 questions (simulating an interrupted run).
    partial = await run_answers(
        db.registry,
        db.slug,
        ds,
        model="fake",
        output=ans_out,
        sample=5,
        profiles=profiles,
        max_questions=2,
    )
    assert len(partial["results"]) == 2
    first_keys = [r["key"] for r in partial["results"]]

    # Inject a deterministic failure on the 3rd question only, then succeed on the rest.
    normal_fake = FakeModel(behavior="normal")
    error_fake = FakeModel(behavior="error")
    call_count = 0

    def build_model(profile: Any) -> FakeModel:
        nonlocal call_count
        call_count += 1
        # Fail the first chat streaming call after resume (2nd call overall).
        if call_count == 2:
            return error_fake
        return normal_fake

    monkeypatch.setattr(profiles, "build", build_model)
    completed = await run_answers(
        db.registry,
        db.slug,
        ds,
        model="fake",
        output=ans_out,
        sample=5,
        profiles=profiles,
    )
    assert len(completed["results"]) == 5
    # Verify the first 2 questions were preserved from the journal without re-running.
    assert [r["key"] for r in completed["results"][:2]] == first_keys
    statuses = [r["status"] for r in completed["results"]]
    assert statuses.count("error") == 1
    assert statuses.count("ok") == 4
    assert completed["aggregates"]["fake/overall"]["errors"] == 1
    for row in completed["results"]:
        if row["status"] == "ok":
            for metric_name in (
                "fact_coverage",
                "citation_precision",
                "gold_citation_recall",
                "unverified_quotes",
                "no_citations",
                "language_match",
            ):
                assert metric_name in row["metrics"]
            assert "total_ms" in row["timing_ms"]
            assert row["usage"] is not None


@pytest.mark.onnx
async def test_full_onnx_retrieval_matches_committed_baseline(
    raw_db: Sandbox, tmp_path: Path
) -> None:
    _allow_loaded_evaluation(raw_db)
    await initialize(raw_db.registry, raw_db.slug, "ONNX evaluation", "oracle_onnx")
    ds = Dataset()
    await build(raw_db.registry, raw_db.slug, ds)
    models_file = tmp_path / "models.toml"
    models_file.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nfast="fake"\n')
    profiles = Profiles(ModelSettings(models_file=models_file))
    translations = {q.question: q.translation for q in ds.questions if q.translation}
    fake = FakeModel(translations=translations)
    planner = SearchPlanner(raw_db.registry, profiles)
    profiles.build = lambda profile: fake  # type: ignore[method-assign]

    out = tmp_path / "retrieval.json"
    result = await run_retrieval(raw_db.registry, raw_db.slug, ds, output=out)
    baseline_path = ds.directory / "baselines/retrieval.json"
    thresholds_path = ds.directory / "baselines/thresholds.json"
    assert baseline_path.is_file() and thresholds_path.is_file()
    base_data = json.loads(baseline_path.read_text(encoding="utf-8"))
    thresholds_data = json.loads(thresholds_path.read_text(encoding="utf-8"))
    summary, failed = compare(base_data, result, thresholds_data)
    assert not failed, summary

    # Also verify the planned variant plumbing with deterministic fake translations on cross-zh-en.
    planned_out = tmp_path / "planned.json"
    planned = await run_retrieval(
        raw_db.registry,
        raw_db.slug,
        ds,
        output=planned_out,
        variants=["planned"],
        category="cross-zh-en",
        planner=planner,
    )
    assert planned["aggregates"]["planned/overall"]["recall@5"] >= 0.65
    assert planned["aggregates"]["planned/overall"]["recall@10"] >= 0.90


@pytest.mark.live
@pytest.mark.onnx
async def test_live_planned_retrieval_and_answers(raw_db: Sandbox, tmp_path: Path) -> None:
    _allow_loaded_evaluation(raw_db)
    await initialize(raw_db.registry, raw_db.slug, "Live evaluation", "oracle_onnx")
    ds = Dataset().subset(["en-01", "en-02", "zh-01", "zh-02", "mix-03", "mix-16"])
    await build(raw_db.registry, raw_db.slug, ds)
    planned_out = tmp_path / "live-planned.json"
    planned = await run_retrieval(
        raw_db.registry,
        raw_db.slug,
        ds,
        output=planned_out,
        variants=["planned"],
        live_plan=True,
        sample=2,
    )
    assert planned["aggregates"]["planned/overall"]["errors"] == 0
    ans_out = tmp_path / "live-answers.json"
    ans = await run_answers(
        raw_db.registry,
        raw_db.slug,
        ds,
        model="claude",
        output=ans_out,
        sample=2,
    )
    assert ans["aggregates"]["claude/overall"]["n"] == 2
