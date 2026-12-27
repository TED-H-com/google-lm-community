"""Derived guides, notebook navigation and mechanically graded retrieval checks."""

import asyncio
from typing import Any

from glm.embed import for_set
from glm.jobs.errors import record_failure
from glm.learn.model import (
    ModelItemError,
    VerificationError,
    checked_guide,
    checked_overview,
    generate,
    item_failure,
)
from glm.learn.runtime import Runtime
from glm.retrieve.text import oracle_query
from glm.retrieve.types import SearchRequest
from glm.store import jobs, learn, learn_content, retrieval, vectors


async def guides(runtime: Runtime) -> dict[str, Any]:
    async with runtime.ctx.connection() as conn:
        sources = await learn_content.sources_for_guides(conn, runtime.policy.max_items)
    completed = 0
    deferred = 0
    errors: list[str] = []
    for source in sources:
        source_id, version = source["id"], source["current_version"]
        async with runtime.ctx.connection() as conn:
            batches = await learn_content.guide_batches(
                conn,
                source_id,
                version,
                runtime.policy.guide_tokens,
                title=source["title"],
                language=runtime.policy.language,
            )
            if batches and int(batches[0][0]["version"]) != version:
                version = int(batches[0][0]["version"])
            parts = await learn_content.guide_parts(conn, source_id, version)
        if any(
            p["part_number"] >= len(batches)
            or (p["char_start"], p["char_end"])
            != (
                batches[p["part_number"]][0]["char_start"],
                batches[p["part_number"]][-1]["char_end"],
            )
            for p in parts
        ):
            async with runtime.write() as conn:
                await learn_content.reset_guide_parts(conn, source_id, version)
            parts = []
        done = {p["part_number"]: p["body"] for p in parts}
        total = len(batches)
        if total == 0:
            deferred += 1
            continue
        remaining = [part for part in range(total) if part not in done]
        part_failed = False
        for part in remaining[: runtime.policy.max_items]:
            passages = batches[part]
            if passages and int(passages[0]["version"]) != version:
                version = int(passages[0]["version"])
                async with runtime.ctx.connection() as conn:
                    batches = await learn_content.guide_batches(
                        conn,
                        source_id,
                        version,
                        runtime.policy.guide_tokens,
                        title=source["title"],
                        language=runtime.policy.language,
                    )
                    parts = await learn_content.guide_parts(conn, source_id, version)
                done = {p["part_number"]: p["body"] for p in parts}
                total = len(batches)
                passages = batches[part] if 0 <= part < total else []
            if not passages:
                continue
            try:
                body = await generate(
                    runtime,
                    f"guide:{source_id}:{version}:{part}",
                    "guide",
                    {"title": source["title"], "passages": passages},
                    validate=lambda raw, p=passages: checked_guide(raw, p),
                )
            except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                raise
            except Exception as exc:
                detail = item_failure(exc)
                part_failed = True
                err_msg = f"guide {source_id}: {detail}"
                errors.append(err_msg)
                async with runtime.write() as conn:
                    await learn_content.save_guide_error(conn, source_id, version, detail)
                continue
            async with runtime.write() as conn:
                await learn_content.save_guide_part(
                    conn,
                    source_id,
                    version,
                    part,
                    body,
                    char_start=passages[0]["char_start"],
                    char_end=passages[-1]["char_end"],
                )
            done[part] = body
            await runtime.ctx.progress({"stage": "guides", "completed": len(done), "total": total})
        if part_failed or len(done) < total:
            deferred += 1
            continue
        ordered = [done[p] for p in sorted(done)]
        summaries = [part["summary"][:1200] for part in ordered]
        # Hierarchical reduction, eight bounded summaries at each level. Leaf
        # summaries persist across runs, so a daily budget never loses that work.
        reduce_failed = False
        for level in range(12):
            if len(summaries) <= 1 or reduce_failed:
                break
            reduced = []
            for index in range(0, len(summaries), 8):
                async with runtime.ctx.connection() as conn:
                    summary = await learn_content.reduction(conn, source_id, version, level, index)
                if summary is None:
                    try:
                        merged = await generate(
                            runtime,
                            f"reduce:{source_id}:{version}:{level}:{index}",
                            "overview",
                            {"summaries": summaries[index : index + 8]},
                            validate=checked_overview,
                        )
                    except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                        raise
                    except Exception as exc:
                        detail = item_failure(exc)
                        reduce_failed = True
                        err_msg = f"guide {source_id}: {detail}"
                        errors.append(err_msg)
                        async with runtime.write() as conn:
                            await learn_content.save_guide_error(conn, source_id, version, detail)
                        break
                    summary = str(merged.get("summary", ""))[:1200] or " "
                    async with runtime.write() as conn:
                        await learn_content.save_reduction(
                            conn, source_id, version, level, index, summary
                        )
                reduced.append(summary)
            summaries = reduced
        if reduce_failed:
            deferred += 1
            continue
        body = {
            "summary": summaries[0] if summaries else "",
            "provenance": "derived",
            "key_points": [p for part in ordered for p in part["key_points"]][:100],
            "questions": list(dict.fromkeys(q for part in ordered for q in part["questions"]))[:20],
            "entities": list(dict.fromkeys(q for part in ordered for q in part["entities"]))[:50],
            "topics": list(dict.fromkeys(q for part in ordered for q in part["topics"]))[:30],
            "passages_covered": sum(len(b) for b in batches),
            "dropped_citations": sum(part["dropped_citations"] for part in ordered),
        }
        async with runtime.write() as conn:
            await learn_content.save_guide(conn, source_id, version, body)
        completed += 1
    return {
        "guides": completed,
        "guides_deferred": deferred,
        **({"errors": errors} if errors else {}),
    }


async def overview(runtime: Runtime) -> dict[str, Any]:
    async with runtime.ctx.connection() as conn:
        items = await learn_content.overview_inputs(conn, min(50, runtime.policy.max_items))
        old = await learn_content.overview(conn)
        gaps = (await learn.listing(conn, "gaps", "open", runtime.policy.max_items))["items"]
    current = {x["id"]: x["current_version"] for x in items}
    previous = old["body"].get("versions", {}) if old else {}
    changes = sum(current.get(k) != previous.get(k) for k in current.keys() | previous.keys())
    fingerprint = learn_content.fingerprint(items)
    guide_versions = {x["id"]: x["current_version"] for x in items if x.get("body")}
    guides_changed = bool(old and old["body"].get("guide_versions", {}) != guide_versions)
    if (
        old
        and not guides_changed
        and (old["fingerprint"] == fingerprint or changes < runtime.policy.overview_changes)
    ):
        return {"overview_updated": False}
    if not items:
        return {"overview_updated": False}
    # Keep the prompt bounded even on a large notebook. The response states coverage.
    selected = [
        {
            "id": x["id"],
            "title": (x["title"] or "")[:200],
            "summary": (x.get("body") or {}).get("summary", "")[:160],
        }
        for x in items
    ]
    try:
        raw = await generate(
            runtime,
            "overview:" + fingerprint,
            "overview",
            {"sources": selected},
            validate=checked_overview,
        )
    except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
        raise
    except Exception as exc:
        detail = item_failure(exc)
        return {"overview_updated": False, "errors": [f"overview: {detail}"]}
    allowed = set(current)
    topics = [
        {
            "name": str(x.get("name", ""))[:300],
            "source_ids": [sid for sid in x.get("source_ids", []) if sid in allowed],
        }
        for x in raw.get("topics", [])[:30]
        if isinstance(x, dict)
    ]
    body = {
        "summary": str(raw.get("summary", ""))[:8000],
        "topics": topics,
        "questions": [str(q)[:500] for q in raw.get("questions", [])[:20]],
        "versions": current,
        "guide_versions": guide_versions,
        "open_gaps": [{"id": g["id"], "question": g["question"]} for g in gaps],
        "recent_changes": [x for x in selected if previous.get(x["id"]) != current[x["id"]]],
        "coverage_limit": min(50, runtime.policy.max_items),
        "provenance": "derived",
    }
    async with runtime.write() as conn:
        await learn_content.save_overview(conn, fingerprint, len(items), body)
    return {"overview_updated": True}


def _checked_question(raw: dict[str, Any], text_content: str) -> dict[str, Any]:
    question, answer = raw.get("question"), raw.get("answer")
    if (
        not isinstance(question, str)
        or not isinstance(answer, str)
        or not answer.strip()
        or answer not in text_content
        or not 1 <= len(question) <= 2000
    ):
        raise VerificationError("Generated question or answer failed verification against passage")
    return {"question": question, "answer": answer}


async def quality(runtime: Runtime, run_id: str, set_id: str | None) -> dict[str, Any]:
    async with runtime.write() as conn:
        await learn_content.sync_questions(conn)
    async with runtime.ctx.connection() as conn:
        existing = await learn_content.questions(conn, runtime.policy.quality_questions)
        samples = await learn_content.question_samples(
            conn, max(0, runtime.policy.quality_questions - len(existing))
        )
    errors: list[str] = []
    verification_failures = 0
    for sample in samples:
        try:
            verified = await generate(
                runtime,
                "question:" + sample["id"],
                "question",
                sample,
                output_tokens=400,
                validate=lambda raw, tc=sample["text_content"]: _checked_question(raw, tc),
            )
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = item_failure(exc)
            errors.append(f"question {sample['id']}: {detail}")
            if isinstance(exc, ModelItemError) and exc.verification:
                verification_failures += 1
                async with runtime.write() as conn:
                    await learn_content.save_question_failure(conn, sample, detail)
            continue
        async with runtime.write() as conn:
            await learn_content.save_question(
                conn,
                sample["id"],
                verified["question"],
                verified["answer"],
                source_id=sample["source_id"],
                version=sample["version"],
                char_start=sample["char_start"],
                char_end=sample["char_end"],
                text_content=sample["text_content"],
            )
    async with runtime.ctx.connection() as conn:
        questions = await learn_content.questions(conn, runtime.policy.quality_questions)
        if not questions:
            has_passages = await learn_content.has_eligible_passages(conn)
            item = None
        else:
            has_passages = True
            item = await vectors.get_set(conn, set_id) if set_id else await vectors.active(conn)
    if not questions or item is None:
        if not has_passages:
            reason = "no eligible passages"
        elif verification_failures or not samples:
            reason = "no verified questions"
        else:
            reason = "question generation failed"
        return {
            "quality": {"measured": False, "reason": reason},
            **({"errors": errors} if errors else {}),
        }
    embedder = for_set(runtime.ctx.registry, runtime.ctx.slug, item)
    reciprocal = []
    for question in questions:
        try:
            # Pin this evaluation to one set without changing the notebook's active set.
            query_vector = await embedder.embed_query(question["question"])
            text_query = oracle_query(question["question"])
            request = SearchRequest(
                query=question["question"],
                k=runtime.policy.quality_k,
                mode="hybrid" if text_query else "vector",
                include_derived=False,
            )
            async with runtime.ctx.connection() as conn:
                hits = await retrieval.search(
                    conn, request, item, text_query, query_vector=query_vector
                )
            rank = next(
                (
                    i + 1
                    for i, hit in enumerate(hits)
                    if hit.source.id == question["source_id"]
                    and hit.chunk.version == question["version"]
                    and hit.chunk.char_start < question["char_end"]
                    and hit.chunk.char_end > question["char_start"]
                    and question["answer_text"] in hit.chunk.text
                ),
                None,
            )
            reciprocal.append(1 / rank if rank else 0)
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = record_failure(exc)
            errors.append(f"quality {question['id']}: {detail}")
    # An unavailable query is not a retrieval-quality score. Keep prior metrics.
    if len(reciprocal) != len(questions):
        return {
            "quality": {"measured": False, "reason": "query evaluation failed"},
            "errors": errors,
        }
    count = len(reciprocal)
    async with runtime.write() as conn:
        result = await learn_content.save_quality(
            conn,
            run_id,
            item.id,
            [q["id"] for q in questions],
            runtime.policy.quality_k,
            sum(v > 0 for v in reciprocal) / count,
            sum(reciprocal) / count,
            runtime.policy.quality_drop,
        )
    return {
        "quality": {
            "measured": True,
            **{
                k: result[k]
                for k in ("sample_size", "k", "recall", "mrr", "alert", "embedding_set_id")
            },
        },
        **({"errors": errors} if errors else {}),
    }
