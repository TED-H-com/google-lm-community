"""Bounded daily steps. Each step is independently queued and resumable."""

import asyncio
from datetime import datetime
from typing import Any

from glm.embed import for_set
from glm.jobs.errors import record_failure
from glm.learn import artifacts, digest, search, service
from glm.learn.fetch import Fetcher
from glm.learn.model import generate, item_failure
from glm.learn.runtime import Runtime
from glm.retrieve import search as retrieve
from glm.retrieve.types import SearchRequest
from glm.store import jobs, learn, learn_content, vectors


async def _record_gap(
    runtime: Runtime, message: dict[str, Any], key: str, *, answered: bool
) -> dict[str, Any] | None:
    while True:
        async with runtime.ctx.connection() as conn:
            active = await vectors.active(conn)
        embedder = for_set(runtime.ctx.registry, runtime.ctx.slug, active)
        vector = await embedder.embed_query(message["question"][:400])
        try:
            async with runtime.write() as conn:
                record = {**message, "created_at": datetime.fromisoformat(message["created_at"])}
                if answered:
                    gap = await learn_content.answer_gap(
                        conn, record, vector, active, runtime.policy.gap_similarity
                    )
                else:
                    gap = await learn_content.observe_gap(
                        conn, record, vector, active, runtime.policy.gap_similarity
                    )
                await learn.save_checkpoint(
                    conn, runtime.owner, key, {"gap_id": gap["id"] if gap else None}
                )
                return gap
        except learn_content.EmbeddingSetChanged:
            continue


async def collect(runtime: Runtime) -> dict[str, Any]:
    async with runtime.write() as conn:
        await learn_content.sync_gaps(conn)
    plan = await runtime.checkpoint("plan:collect")
    if plan is None:
        async with runtime.ctx.connection() as conn:
            records = await learn_content.unanswered(conn, runtime.policy.max_items)
            grounded = await learn_content.grounded_answers(conn, runtime.policy.max_items)
        plan = {
            "items": [
                {**r, "created_at": r["created_at"].isoformat()} for r in records if r["question"]
            ],
            "grounded": [
                {**r, "created_at": r["created_at"].isoformat()} for r in grounded if r["question"]
            ],
        }
        await runtime.save("plan:collect", plan)
    errors: list[str] = []
    collected = 0
    answered = 0
    for message in plan["items"]:
        key = "observed:" + message["id"]
        saved = await runtime.checkpoint(key)
        if saved is not None:
            if saved.get("error"):
                errors.append(saved["error"])
            else:
                collected += 1
            continue
        try:
            await _record_gap(runtime, message, key, answered=False)
            collected += 1
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = record_failure(exc)
            err = f"collect {message['id']}: {detail}"
            errors.append(err)
            await runtime.save(key, {"error": err})
    for message in plan.get("grounded", []):
        key = "answered:" + message["id"]
        saved = await runtime.checkpoint(key)
        if saved is not None:
            if saved.get("gap_id"):
                answered += 1
            continue
        try:
            matched = await _record_gap(runtime, message, key, answered=True)
            if matched:
                answered += 1
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = record_failure(exc)
            err = f"collect {message['id']}: {detail}"
            errors.append(err)
            await runtime.save(key, {"error": err})
    return {
        "gaps_collected": collected,
        **({"gaps_answered": answered} if answered else {}),
        **({"errors": errors} if errors else {}),
    }


async def watches(runtime: Runtime, watch_id: str | None) -> dict[str, Any]:
    plan = await runtime.checkpoint("plan:watches")
    if plan is None:
        async with runtime.ctx.connection() as conn:
            records = await learn.due_watches(conn, runtime.policy.max_items, watch_id)
            has_sources = await learn.has_sources_watch(conn)
        ids = [w["id"] for w in records]
        if watch_id is None and not has_sources:
            ids.append("builtin:sources")
        plan = {"ids": ids}
        await runtime.save("plan:watches", plan)
    checked, candidates, skipped_entries, errors = 0, 0, 0, []
    fetcher = Fetcher(runtime)
    for item_id in plan["ids"]:
        key = "watch:" + item_id
        result = await runtime.checkpoint(key)
        if result is None:
            if item_id == "builtin:sources":
                watch = {
                    "id": "builtin:sources",
                    "kind": "sources",
                    "config": {"target": "", "interval_hours": 24},
                    "failures": 0,
                }
            else:
                async with runtime.ctx.connection() as conn:
                    try:
                        watch = await learn.get(conn, "watches", item_id)
                    except KeyError:
                        continue
            try:
                result = await service.run_watch(runtime, fetcher, watch)
                error = "; ".join(result.get("errors", []))[:1000] or None
            except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                raise
            except Exception as exc:
                error = record_failure(exc)
                result = {"checked": 0, "candidates": 0, "error": f"watch {item_id}: {error}"}
            async with runtime.write() as conn:
                if item_id != "builtin:sources":
                    await learn.checked_watch(conn, watch, error)
                await learn.save_checkpoint(conn, runtime.owner, key, result)
        checked += result["checked"]
        candidates += result["candidates"]
        skipped_entries += int(result.get("skipped_entries", 0))
        if result.get("error"):
            errors.append(result["error"])
        if result.get("errors"):
            errors.extend(result["errors"])
    return {
        "checked": checked,
        "candidates": candidates,
        "errors": errors,
        **({"skipped_entries": skipped_entries} if skipped_entries else {}),
    }


async def gaps(runtime: Runtime) -> dict[str, Any]:
    if not search.has_provider():
        return {"gap_candidates": 0, "search_configured": False}
    plan = await runtime.checkpoint("plan:gaps")
    if plan is None:
        async with runtime.ctx.connection() as conn:
            items = await learn_content.open_gaps(conn, runtime.policy.max_items)
        plan = {"items": items}
        await runtime.save("plan:gaps", plan)
    count, errors = 0, []
    fetcher = Fetcher(runtime)
    for gap in plan["items"]:
        key = "gap-search:" + gap["id"]
        saved = await runtime.checkpoint(key)
        if saved is None:
            async with runtime.write() as conn:
                current = await learn.get(conn, "gaps", gap["id"])
                if current["state"] not in {"open", "searching"}:
                    continue
                await learn.gap_state(conn, gap["id"], "searching")
            detail: str | None = None
            try:
                rewrite = await generate(
                    runtime,
                    "rewrite:" + gap["id"],
                    "rewrite",
                    {"question": gap["question"][:2000]},
                    output_tokens=300,
                )
                queries = list(
                    dict.fromkeys([gap["question"][:2000], str(rewrite.get("query", ""))[:2000]])
                )
                found = []
                engine = search.provider(fetcher)
                for query in queries[:2]:
                    if query.strip():
                        found.extend(await engine.search(query, runtime.policy.max_items))
                added = await service.suggest(runtime, found, gap_id=gap["id"])
                saved = {"candidates": added}
            except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                raise
            except Exception as exc:
                detail = item_failure(exc)
                saved = {"candidates": 0, "error": f"gap {gap['id']}: {detail}"}
            async with runtime.write() as conn:
                await learn_content.searched_gap(conn, gap["id"])
                await learn.gap_error(conn, gap["id"], detail)
                await learn.save_checkpoint(conn, runtime.owner, key, saved)
        count += saved["candidates"]
        if saved.get("error"):
            errors.append(saved["error"])
    return {"gap_candidates": count, "errors": errors}


async def resolve(runtime: Runtime) -> dict[str, Any]:
    async with runtime.ctx.connection() as conn:
        items = await learn_content.resolvable_gaps(conn, runtime.policy.max_items)
    resolved = []
    for gap in items:
        try:
            result = await retrieve(
                runtime.ctx.registry,
                runtime.ctx.slug,
                SearchRequest(
                    query=gap["question"], source_ids=[gap["source_id"]], include_derived=False, k=3
                ),
            )
            hit = next(
                (
                    h
                    for h in result.hits
                    if h.text_rank is not None and h.source.provenance == "original"
                ),
                None,
            )
            if not hit:
                async with runtime.write() as conn:
                    await learn_content.reopen_unmatched_gap(conn, gap["id"])
                continue
            value = {
                "question": gap["question"],
                "source_id": hit.source.id,
                "version": hit.chunk.version,
                "char_start": hit.chunk.char_start,
                "char_end": hit.chunk.char_end,
            }
            async with runtime.write() as conn:
                if not await learn_content.resolve_gap(
                    conn, gap["id"], hit.source.id, hit.chunk.version
                ):
                    continue
                await learn.save_checkpoint(conn, runtime.owner, "resolved:" + gap["id"], value)
            resolved.append(value)
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = record_failure(exc)
            error = f"gap {gap['id']}: {detail}"
            async with runtime.write() as conn:
                await learn.gap_error(conn, gap["id"], detail)
                await learn.save_checkpoint(
                    conn, runtime.owner, "error:resolve:" + gap["id"], {"error": error}
                )
    # Recovered completions must also appear in the digest after a crash.
    async with runtime.ctx.connection() as conn:
        resolved = await learn.checkpoint_results(conn, runtime.owner, "resolved:")
        errors = await learn.checkpoint_results(conn, runtime.owner, "error:resolve:")
    return {"resolved": resolved, "errors": [r["error"] for r in errors]}


async def execute_stage(runtime: Runtime, run: dict[str, Any]) -> dict[str, Any]:
    stage = learn.STAGES[run["stage"]]
    match stage:
        case "collect":
            return await collect(runtime)
        case "watches":
            return await watches(runtime, run["options"].get("watch_id"))
        case "gaps":
            return await gaps(runtime)
        case "guides":
            return await artifacts.guides(runtime)
        case "resolve":
            return await resolve(runtime)
        case "overview":
            return await artifacts.overview(runtime)
        case "quality":
            return await artifacts.quality(
                runtime, run["id"], run["options"].get("embedding_set_id")
            )
        case "housekeeping":
            async with runtime.write() as conn:
                storage = await learn_content.housekeeping(
                    conn,
                    runtime.policy.inbox_days,
                    runtime.policy.retention_days,
                    runtime.policy.max_items,
                )
                hk_errors = storage.pop("errors", [])
                return {"storage": storage, **({"errors": hk_errors} if hk_errors else {})}
        case "digest":
            return await digest.digest(runtime, run, run["report"])
        case _:
            return {}
