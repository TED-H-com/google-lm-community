"""Retrieval and answer evaluation runners with resumable journal persistence."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from glm.answer.service import Answers, Prepared
from glm.answer.types import Message, MessageRequest, Thread
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.evaluate.build import inventory
from glm.evaluate.dataset import Dataset
from glm.evaluate.results import SCHEMA, Journal, aggregates, code_version
from glm.evaluate.scoring import (
    answer_context_score,
    answer_score,
    effective_context_mode,
    locate,
    retrieval_score,
)
from glm.jobs.errors import record_failure
from glm.llm.base import ModelError, Turn
from glm.llm.profiles import Profiles
from glm.retrieve import search
from glm.retrieve.planning import FIRST_TURN_TRANSLATION_SYSTEM, SearchPlanner
from glm.retrieve.types import SearchRequest
from glm.store import chat, evaluate, notebook

AnswerContextMode = Literal["auto", "retrieval", "full"]


class EvaluationAnswers(Answers):
    """Avoid spending an extra fast-model call per question to title throwaway threads."""

    async def title(self, prepared: Prepared, assistant: Message) -> Thread:
        title = prepared.request.content.strip().replace("\n", " ")[:80] or "Evaluation"
        async with self.registry.connection(prepared.slug) as conn, transaction(conn):
            return await chat.rename_thread(conn, prepared.thread_id, title, automatic=True)


async def run_retrieval(
    registry: DatabaseRegistry,
    slug: str,
    dataset: Dataset,
    *,
    output: Path | None = None,
    variants: list[str] | None = None,
    live_plan: bool = False,
    sample: int | None = None,
    category: str | None = None,
    planner: SearchPlanner | None = None,
    fresh_output: bool = False,
) -> dict[str, Any]:
    inv = await inventory(registry, slug, dataset)
    by_source_id = {row["id"]: doc_id for doc_id, row in inv.items()}
    questions = dataset.select(sample=sample, category=category)
    chosen_variants = variants or (
        ["text", "vector", "hybrid", "gold"] + (["planned"] if live_plan else [])
    )
    allowed = {"text", "vector", "hybrid", "gold", "planned"}
    if set(chosen_variants) - allowed:
        raise ValueError(f"Unknown retrieval variants: {sorted(set(chosen_variants) - allowed)}")
    planned = "planned" in chosen_variants
    async with registry.connection(slug) as conn:
        emb = await evaluate.embedding_config(conn)
        nb = await notebook.get(conn) if planned else None
    config = {
        "kind": "retrieval",
        "dataset": dataset.fingerprint(),
        "question_ids": [q.id for q in questions],
        "variants": chosen_variants,
        "embedding": emb,
    }
    if planned:
        injected = planner is not None
        profiles = planner.profiles if planner is not None else Profiles()
        try:
            fast_name, fast_profile = await profiles.resolve(
                notebook_settings=nb.settings if nb else {}, slot="fast"
            )
        except ModelError:
            raise ValueError(
                "The notebook's Fast profile is unavailable. Configure it or run without planned."
            ) from None
        if fast_profile.provider == "fake" and (live_plan or not injected):
            raise ValueError(
                "Planned retrieval requires a non-fake Fast profile. Run without planned "
                "for a model-free control."
            )
        if planner is None:
            planner = SearchPlanner(registry, profiles)
        config["fast_model"] = {
            "profile": fast_name,
            "provider": fast_profile.provider,
            "model": fast_profile.model,
        }
        config["default_planner_prompt_sha256"] = hashlib.sha256(
            planner.plan_system.encode()
        ).hexdigest()
        if planner.settings.answer_first_turn_translate_only:
            config["first_turn_translation_prompt_sha256"] = hashlib.sha256(
                FIRST_TURN_TRANSLATION_SYSTEM.encode()
            ).hexdigest()
    journal = Journal(output, config, fresh=fresh_output) if output else None
    rows_out: list[dict[str, Any]] = []
    try:
        for variant in chosen_variants:
            for q in questions:
                key = f"{variant}:{q.id}"
                if journal and key in journal.done:
                    continue
                gold = locate(q, inv)
                expand = variant == "planned"
                mode = "hybrid" if variant in {"gold", "planned"} else variant
                standalone = q.previous_turn.question if q.previous_turn else q.question
                queries = (
                    ([standalone, q.translation] if q.translation else [standalone])
                    if variant == "gold"
                    else None
                )
                history = (
                    [
                        Turn(role="user", content=q.previous_turn.question),
                        Turn(role="assistant", content=q.previous_turn.answer),
                    ]
                    if expand and q.previous_turn
                    else None
                )
                result = await search(
                    registry,
                    slug,
                    SearchRequest(
                        query=q.question,
                        k=20,
                        mode=mode,  # type: ignore[arg-type]
                        include_derived=False,
                        expand=expand,
                    ),
                    queries=queries,
                    planner=planner if expand else None,
                    history=history,
                )
                metrics = retrieval_score(gold, result.hits)
                warmup = result.timing_ms.get("session_warmup_ms", 0.0)
                timing_ms = {
                    "total_ms": max(0.0, result.timing_ms.get("total_ms", 0.0) - warmup),
                    "search_ms": result.timing_ms.get("search_ms", 0.0),
                    "embedding_ms": result.timing_ms.get("embedding_ms", 0.0),
                    "session_warmup_ms": warmup if warmup > 0 else None,
                    "planning_ms": result.timing_ms.get("planning_ms"),
                }
                top_hits = [
                    {
                        "rank": idx,
                        "document": by_source_id.get(h.source.id, h.source.id),
                        "source_id": h.source.id,
                        "chunk_id": h.chunk.id,
                        "score": h.score,
                        "vector_rank": h.vector_rank,
                        "text_rank": h.text_rank,
                        "char_start": h.chunk.char_start,
                        "char_end": h.chunk.char_end,
                        "preview": h.chunk.text[:160],
                    }
                    for idx, h in enumerate(result.hits[:5], 1)
                ]
                row = {
                    "key": key,
                    "variant": variant,
                    "question_id": q.id,
                    "question": q.question,
                    "category": q.category,
                    "language": q.language,
                    "language_pair": dataset.language_pair(q),
                    "answerable": q.answerable,
                    "without_history": bool(
                        q.previous_turn and variant in {"text", "vector", "hybrid"}
                    ),
                    "queries": result.queries,
                    "planning": result.planning,
                    "status": "ok",
                    "error": None,
                    "metrics": metrics,
                    "timing_ms": timing_ms,
                    "usage": None,
                    "top_hits": top_hits,
                }
                if journal:
                    journal.append(row)
                else:
                    rows_out.append(row)
        if journal:
            return journal.save()
    finally:
        if journal:
            journal.close()
    return {
        "schema": SCHEMA,
        "config": config,
        "code": code_version(),
        "created_at": datetime.now(UTC).isoformat(),
        "results": rows_out,
        "aggregates": aggregates(rows_out),
    }


async def run_answers(
    registry: DatabaseRegistry,
    slug: str,
    dataset: Dataset,
    *,
    model: str,
    output: Path,
    sample: int | None = None,
    category: str | None = None,
    profiles: Profiles | None = None,
    max_questions: int | None = None,
    context_mode: AnswerContextMode = "auto",
) -> dict[str, Any]:
    inv = await inventory(registry, slug, dataset)
    async with registry.connection(slug) as conn:
        emb = await evaluate.embedding_config(conn)
        passages = await evaluate.passage_ranges(conn)
        nb = await notebook.get(conn)
    prof = profiles or Profiles()
    settings = nb.settings if nb else {}
    profile_name, profile_obj = await prof.resolve(model, settings)
    try:
        fast_name, fast_profile = await prof.resolve(notebook_settings=settings, slot="fast")
        fast = {
            "profile": fast_name,
            "provider": fast_profile.provider,
            "model": fast_profile.model,
        }
    except ModelError:
        # Production planning can fall back when Fast is unavailable.
        fast = None
    answers = EvaluationAnswers(registry, profiles=prof)
    questions = dataset.select(sample=sample, category=category)
    config = {
        "kind": "answers",
        "answer_scoring_version": 4,
        "requested_context_mode": context_mode,
        "fast_model": fast,
        "default_planner_prompt_sha256": hashlib.sha256(
            answers.planner.plan_system.encode()
        ).hexdigest(),
        "dataset": dataset.fingerprint(),
        "question_ids": [q.id for q in questions],
        "variants": [profile_name],
        "embedding": emb,
        "model": {
            "profile": profile_name,
            "provider": profile_obj.provider,
            "model": profile_obj.model,
        },
    }
    if answers.settings.answer_first_turn_translate_only:
        config["first_turn_translation_prompt_sha256"] = hashlib.sha256(
            FIRST_TURN_TRANSLATION_SYSTEM.encode()
        ).hexdigest()
    journal = Journal(output, config)
    processed = 0
    try:
        for q in questions:
            key = f"{profile_name}:{q.id}"
            if key in journal.done:
                continue
            if max_questions is not None and processed >= max_questions:
                break
            gold = locate(q, inv)
            content = ""
            citations_out: list[dict[str, Any]] = []
            evidence_level = None
            gap = None
            planning_out = None
            context_out: dict[str, Any] | None = None
            trace: dict[str, Any] = {}
            try:
                async with registry.connection(slug) as conn, transaction(conn):
                    thread_id = await evaluate.seed_thread(
                        conn,
                        title=f"eval:{q.id}",
                        previous_question=q.previous_turn.question if q.previous_turn else None,
                        previous_answer=q.previous_turn.answer if q.previous_turn else None,
                    )
                prepared = await answers.prepare(
                    slug,
                    thread_id,
                    MessageRequest(
                        content=q.question, model=profile_name, context_mode=context_mode
                    ),
                )
                exchange = await answers.answer(prepared)
                assistant = exchange.assistant_message
                async with registry.connection(slug) as conn:
                    trace = await evaluate.get_trace(conn, assistant.id)
                planning_out = trace.get("planning")
                mode = effective_context_mode(trace)
                if mode is not None:
                    context_out = {
                        "effective_mode": mode,
                        "writer_passage_ids": trace.get("passage_ids"),
                    }
                t_ms = trace.get("timing_ms") or {}
                warmup = t_ms.get("session_warmup_ms") or 0.0
                timing_ms: dict[str, Any] = {
                    "planning_ms": t_ms.get("planning_ms"),
                    "search_ms": t_ms.get("search_ms"),
                    "first_text_ms": trace.get("first_text_ms"),
                    "total_ms": trace.get("total_ms"),
                    "session_warmup_ms": warmup if warmup > 0 else None,
                }
                usage = assistant.usage.model_dump() if assistant.usage else trace.get("usage")
                content = assistant.content
                evidence_level = assistant.evidence
                gap = assistant.gap
                citations_out = [c.model_dump(mode="json") for c in assistant.citations]
                if assistant.status == "failed" or assistant.error:
                    status = "error"
                    error = assistant.error or {
                        "code": "answer_failed",
                        "detail": "Assistant message failed",
                    }
                    metrics: dict[str, Any] = {}
                else:
                    status = "ok"
                    error = None
                    metrics = answer_score(q, assistant, gold, inv, trace)
            except Exception as exc:
                status = "error"
                error = {
                    "code": "answer_failed",
                    "detail": record_failure(exc),
                }
                metrics = {}
                timing_ms = {}
                usage = None
            metrics.update(answer_context_score(gold, trace, passages))
            row = {
                "key": key,
                "variant": profile_name,
                "question_id": q.id,
                "question": q.question,
                "category": q.category,
                "language": q.language,
                "language_pair": dataset.language_pair(q),
                "answerable": q.answerable,
                "status": status,
                "error": error,
                "answer": content,
                "evidence": evidence_level,
                "gap": gap,
                "planning": planning_out,
                "context": context_out,
                "citations": citations_out,
                "metrics": metrics,
                "timing_ms": timing_ms,
                "usage": usage,
            }
            journal.append(row)
            processed += 1
        return journal.save()
    finally:
        journal.close()
