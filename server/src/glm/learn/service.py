"""Watch discovery and accepted-source intake; extraction/embedding stay in ingestion."""

import asyncio
from datetime import datetime
from typing import Any

from glm.dto import EmbeddingSet, SourceCreate, utc
from glm.embed import for_set
from glm.ingest import service as ingest
from glm.ingest.fetch import canonical_url
from glm.ingest.youtube import is_youtube
from glm.jobs.errors import record_failure
from glm.learn import feeds, search
from glm.learn.fetch import Fetcher
from glm.learn.runtime import Runtime
from glm.learn.search import SearchItem
from glm.store import jobs, learn, learn_content, sources, vector_retry, vectors


async def suggest(
    runtime: Runtime,
    items: list[SearchItem],
    *,
    watch: dict[str, Any] | None = None,
    gap_id: str | None = None,
) -> int:
    async with runtime.ctx.connection() as conn:
        active = await vectors.active(conn)
    count = 0
    for index, item in enumerate(items[: runtime.policy.max_items]):
        key = (
            f"suggest:{watch['id'] if watch else gap_id}:"
            f"{learn.url_hash(item.entry_id or item.url)}"
        )
        cached = await runtime.checkpoint(key)
        if cached is not None:
            count += cached["added"]
            continue
        try:

            async def run(
                item_set: EmbeddingSet, candidate_item: SearchItem = item, checkpoint_key: str = key
            ) -> bool:
                # Bound E5 input without sending a notebook to search.
                embedder = for_set(runtime.ctx.registry, runtime.ctx.slug, item_set)
                vector = await embedder.embed_query(
                    (candidate_item.title + " " + candidate_item.snippet).strip()[:400]
                    or candidate_item.url[:400]
                )
                async with runtime.write() as conn:
                    score = await learn_content.relevance(conn, vector, item_set)
                    candidate = await learn.candidate(
                        conn,
                        url=canonical_url(candidate_item.url),
                        title=candidate_item.title,
                        snippet=candidate_item.snippet,
                        origin="gap" if gap_id else "watch",
                        reason="gap_search"
                        if gap_id
                        else f"watch_{watch['kind'] if watch else 'query'}",
                        relevance=score,
                        watch_id=watch["id"] if watch else None,
                        gap_id=gap_id,
                        entry_id=candidate_item.entry_id,
                    )
                    if candidate and watch:
                        await learn.accept(
                            conn, candidate["id"], automatic=True, run_id=runtime.owner
                        )
                    await learn.save_checkpoint(
                        conn, runtime.owner, checkpoint_key, {"added": int(candidate is not None)}
                    )
                return candidate is not None

            active, added = await vector_retry.on_active_set(
                runtime.ctx.registry, runtime.ctx.slug, active, run
            )
            count += int(added)
        except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
            raise
        except Exception as exc:
            detail = record_failure(exc)
            await runtime.save(key, {"added": 0, "error": f"candidate: {detail}"})
        await runtime.ctx.progress(
            {"stage": "discover", "completed": index + 1, "total": len(items)}
        )
    return count


async def refresh_source(
    runtime: Runtime, fetcher: Fetcher, source: dict[str, Any], interval_hours: int = 24
) -> dict[str, Any]:
    key = "refresh:" + source["id"]
    saved = await runtime.checkpoint(key)
    if saved is not None:
        return saved
    async with runtime.ctx.connection() as conn:
        current = await sources.get(conn, source["id"])
    if (
        current is None
        or current.deleted_at is not None
        or current.publisher_document_id is not None
        or current.provenance != "original"
        or not current.enabled
    ):
        return {"skipped": True}
    # The page is only a validator probe. Ingestion owns all source bytes and
    # URL-specific behavior, including captions and future extractors.
    if not is_youtube(current.origin_uri or ""):
        async with runtime.ctx.connection() as conn:
            cached = await learn.http_info(conn, current.origin_uri or "")
        learn_meta = current.metadata.get("learn") or {}
        checked_at = current.last_checked_at
        if learn_meta.get("checked_at"):
            try:
                checked_at = utc(datetime.fromisoformat(learn_meta["checked_at"]))
            except (ValueError, TypeError):
                checked_at = None
        conditional = bool(
            current.status == "ready"
            and checked_at
            and not learn_meta.get("last_error")
            and cached
            and utc(cached["checked_at"]) <= checked_at
        )
        doc = await fetcher.get(
            current.origin_uri or "", headers_only=True, conditional=conditional
        )
        if doc.status == 304:
            result = {"source_id": current.id, "unchanged": True}
            async with runtime.write() as conn:
                await learn.checked_source_refresh(conn, current.id, interval_hours)
                await learn.save_checkpoint(conn, runtime.owner, key, result)
            return result
    else:
        await runtime.reserve(pages_fetched=1)
    async with runtime.write() as conn:
        current = await sources.get(conn, source["id"])
        if (
            current is None
            or current.deleted_at is not None
            or current.publisher_document_id is not None
            or current.provenance != "original"
            or not current.enabled
        ):
            result = {"skipped": True}
        else:
            job = await ingest.enqueue(conn, current.id, None, None, "refresh", "learn")
            result = {"source_id": current.id, "job_id": job.id}
            await learn.checked_source_refresh(conn, current.id, interval_hours)
        await learn.save_checkpoint(conn, runtime.owner, key, result)
    return result


async def run_watch(runtime: Runtime, fetcher: Fetcher, watch: dict[str, Any]) -> dict[str, Any]:
    config, kind = watch["config"], watch["kind"]
    target = config["target"]
    if kind == "sources":
        key = "source-plan:" + watch["id"]
        plan = await runtime.checkpoint(key)
        if plan is None:
            async with runtime.ctx.connection() as conn:
                records = await learn_content.url_sources(
                    conn, runtime.policy.max_items, config["interval_hours"]
                )
            plan = {"items": [{"id": s["id"], "origin_uri": s["origin_uri"]} for s in records]}
            await runtime.save(key, plan)
        checked = 0
        errors: list[str] = []
        for source in plan["items"]:
            key_item = "refresh:" + source["id"]
            saved = await runtime.checkpoint(key_item)
            if saved is not None:
                if saved.get("error"):
                    errors.append(saved["error"])
                elif not saved.get("skipped"):
                    checked += 1
                continue
            try:
                res = await refresh_source(runtime, fetcher, source, config["interval_hours"])
                if not res.get("skipped"):
                    checked += 1
            except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                raise
            except Exception as exc:
                detail = record_failure(exc)
                err_msg = f"source {source['id']}: {detail}"
                errors.append(err_msg)
                async with runtime.write() as conn:
                    await learn.checked_source_refresh(
                        conn, source["id"], config["interval_hours"], detail
                    )
                    await learn.save_checkpoint(
                        conn, runtime.owner, key_item, {"source_id": source["id"], "error": err_msg}
                    )
        return {"checked": checked, "candidates": 0, "errors": errors}
    if kind == "url":
        async with runtime.ctx.connection() as conn:
            source = await learn_content.source_by_url(conn, target)
        if source:
            if source["provenance"] == "original" and source["enabled"]:
                try:
                    await refresh_source(runtime, fetcher, source, config["interval_hours"])
                except (jobs.LeaseLost, asyncio.CancelledError, learn.BudgetExceeded):
                    raise
                except Exception as exc:
                    detail = record_failure(exc)
                    async with runtime.write() as conn:
                        await learn.checked_source_refresh(
                            conn, source["id"], config["interval_hours"], detail
                        )
                    raise
            return {"checked": 1, "candidates": 0}
        # A display fallback is not a producer-given title. Leave an unnamed watch
        # untitled so ingestion can derive and update the document's own title.
        items = [SearchItem(url=target, title=config["title"], snippet="")]
        skipped = 0
    elif kind == "query":
        engine = search.provider(fetcher)
        items = await engine.search(target, runtime.policy.max_items)
        skipped = int(getattr(engine, "last_skipped", 0))
    else:
        conditional = False
        if kind != "sitemap" and watch.get("last_checked_at") and not watch.get("last_error"):
            async with runtime.ctx.connection() as conn:
                cached = await learn.http_info(conn, target)
            # A fetched body may not have been processed before a budget stop or
            # process exit. Only validate responses predating a completed watch.
            conditional = bool(
                cached and utc(cached["checked_at"]) <= utc(watch["last_checked_at"])
            )
        document = await fetcher.get(target, conditional=conditional)
        if document.status == 304:
            items, skipped = [], 0
        else:
            cursor_state = dict(watch.get("cursor_state") or {})
            offset = int(cursor_state.get("offset", 0)) if kind == "sitemap" else 0
            items, next_offset, skipped = feeds.parse_feed(
                document.data,
                document.final_url,
                runtime.policy.max_items,
                sitemap=kind == "sitemap",
                prefix=config.get("url_prefix"),
                offset=offset,
            )
            if kind == "sitemap" and next_offset != offset:
                async with runtime.write() as conn:
                    await learn.save_watch_cursor(conn, watch["id"], {"offset": next_offset})
    count = await suggest(runtime, items, watch=watch)
    async with runtime.ctx.connection() as conn:
        results = await learn.checkpoint_results(conn, runtime.owner, f"suggest:{watch['id']}:")
    return {
        "errors": [r["error"] for r in results if r.get("error")],
        "checked": 1,
        "candidates": count,
        **({"skipped_entries": skipped} if skipped else {}),
    }


async def accept_candidate(runtime: Runtime, item_id: str) -> dict[str, Any]:
    async with runtime.ctx.connection() as conn:
        item = await learn.get(conn, "inbox", item_id)
        if item["state"] != "accepted" or item["source_id"]:
            return {"source_id": item["source_id"], "skipped": True}
        existing = await learn_content.source_by_url(conn, item["url"])
    async with runtime.write() as conn:
        # Recheck inside the lease-fenced transaction: a concurrent acceptance
        # can have created this URL since the initial read.
        existing = await learn_content.source_by_url(conn, item["url"])
        if existing:
            job = None
            if existing["status"] == "failed" or not existing["current_version"]:
                job = await ingest.enqueue(conn, existing["id"], None, None, "create", "learn")
            await learn.accepted_source(conn, item_id, existing["id"], None)
            return {
                "source_id": existing["id"],
                "duplicate": True,
                "job_id": job.id if job else None,
            }
        await learn.reserve(conn, runtime.policy, {"new_sources": 1, "pages_fetched": 1})
        result = await ingest.create(
            conn,
            SourceCreate(
                kind="url",
                title=item["title"] or None,
                origin_uri=item["url"],
                provenance="original",
                created_by="learn",
                metadata={
                    "learn": {
                        "candidate_id": item_id,
                        "watch_id": item["watch_id"],
                        "gap_id": item["gap_id"],
                        "origin": item["origin"],
                    }
                },
            ),
            None,
        )
        source_id = result["source"]["id"]
        await learn.accepted_source(conn, item_id, source_id, None)
        return {"source_id": source_id, "job_id": result["job"].id if result["job"] else None}
