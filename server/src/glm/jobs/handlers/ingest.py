"""The shared source.ingest seam; stale requests/attempts cannot publish or fail newer work."""

import asyncio
import hashlib
import time

from glm.db.sql import transaction
from glm.dto import JsonObject, SourcePatch
from glm.embed import estimate_tokens, for_set
from glm.ingest import service
from glm.ingest.chunk import chunk_text, embedding_text
from glm.ingest.encoding import han_ratio
from glm.ingest.extract import ExtractionError, UnsupportedMedia, extract, sniff
from glm.ingest.fetch import fetch
from glm.ingest.ocr import extract_image_with_ocr, extract_pdf_with_ocr
from glm.ingest.publish_settings import PublishedTextTooLarge, PublishSettings
from glm.ingest.settings import IngestSettings
from glm.ingest.titles import resolve_title
from glm.ingest.transcribe import OpenAITranscriber
from glm.ingest.youtube import captions, is_youtube, transcript
from glm.jobs.context import JobContext
from glm.jobs.errors import JobInputError, public_failure
from glm.jobs.registry import job_handler
from glm.store import blobs, ingest_ocr, ingestion, jobs, notebook, publish, sources, vectors


@job_handler("source.ingest")
async def ingest(ctx: JobContext, payload: JsonObject) -> JsonObject:
    settings = IngestSettings()
    started = time.perf_counter()
    publication = None
    source = None
    try:
        async with ctx.connection() as conn, transaction(conn):
            source = await ingestion.fence(conn, ctx.job)
            if source is None:
                return {"superseded": True}
            if source.publisher_document_id:
                publication = await publish.worker_receipt(conn, ctx.job)
                if publication and publication["state"] == "ready":
                    return {"source_id": source.id, "version": publication["evidence_version"]}
                if publication:
                    source = publish.overlay(source, publication)
            await sources.set_status(conn, source.id, "processing")
            active = await vectors.active(conn)
            nb = await notebook.get(conn)
            notebook_settings = nb.settings if nb else {}
        await ctx.progress({"stage": "fetch", "fraction": 0.05})
        raw_hash = payload.get("raw_sha256")
        media = payload.get("media_type")
        charset = None
        extracted = None
        fetched_metadata = {}
        if raw_hash:
            async with ctx.connection() as conn:
                data = await blobs.get(conn, raw_hash)
            if source.kind == "url":
                charset = source.metadata.get("response_charset") or source.metadata.get("encoding")
                media = source.metadata.get("response_media_type") or media
                method = source.metadata.get("extraction", {})
                if (
                    is_youtube(source.origin_uri or "")
                    and isinstance(method, dict)
                    and method.get("method") in {"captions", "manual_captions"}
                    and data is not None
                ):
                    extracted = await asyncio.to_thread(
                        captions,
                        data,
                        {
                            "extraction": method,
                            "caption_language": source.metadata.get("caption_language"),
                        },
                    )
            if data is None:
                raise JobInputError("Original bytes are missing; upload the source again")
        else:
            fetched = await fetch(source.origin_uri or "", settings)
            fetched_metadata["final_url"] = fetched.final_url
            if is_youtube(source.origin_uri or ""):
                extracted, fetched = await transcript(fetched, settings)
            data, media, charset = fetched.data, fetched.media_type, fetched.charset
            fetched_metadata["response_media_type"] = media
            fetched_metadata["response_charset"] = charset
            raw_hash = hashlib.sha256(data).hexdigest()
            async with ctx.connection() as conn, transaction(conn):
                if await ingestion.fence(conn, ctx.job) is None:
                    return {"superseded": True}
        await ctx.progress({"stage": "extract", "fraction": 0.15})
        if extracted is None:
            filename = (
                str(
                    fetched_metadata.get("final_url")
                    or source.metadata.get("final_url")
                    or source.origin_uri
                    or ""
                )
                if source.kind == "url"
                else ""
                if source.kind in {"text", "note"}
                else str(source.metadata.get("filename") or source.title or "")
            )
            if source.kind in {"text", "note"}:
                media = media or source.media_type or "text/markdown"
            detected = await asyncio.to_thread(sniff, data, filename, media, charset=charset)
            if detected.startswith(("audio/", "video/")):
                extracted = await OpenAITranscriber(settings).transcribe(data, filename, detected)
            elif detected.startswith("image/") and detected != "image/svg+xml":
                extracted = await extract_image_with_ocr(
                    data,
                    detected,
                    settings=settings,
                    notebook_settings=notebook_settings,
                    ctx=ctx,
                )
            elif detected == "application/pdf":
                extracted = await extract_pdf_with_ocr(
                    data,
                    settings=settings,
                    notebook_settings=notebook_settings,
                    ctx=ctx,
                )
            else:
                async with asyncio.timeout(settings.extract_timeout):
                    extracted = await asyncio.to_thread(
                        extract, data, filename, media, charset=charset
                    )
        if publication and len(extracted.text.encode()) > PublishSettings().text_bytes:
            raise PublishedTextTooLarge("Publisher extracted text exceeds the byte limit")
        extracted.metadata.setdefault(
            "extraction",
            {
                "method": "text_extraction",
                "model": None,
                "extractor": extracted.extractor,
            },
        )
        if settings.answer_bilingual_preview:
            from glm.ingest.planning_language import MARKER, language_signals

            ratio, mixed_prose = await asyncio.to_thread(language_signals, extracted.text)
            extracted.metadata[MARKER] = mixed_prose
        else:
            ratio = await asyncio.to_thread(han_ratio, extracted.text)
        # A no-change refresh should not pay for embedding.
        async with ctx.connection() as conn:
            previous = await ingestion.version(conn, source.id) if source.current_version else None
        unchanged = (
            previous
            and previous["content_sha256"] == hashlib.sha256(extracted.text.encode()).hexdigest()
        )
        rebuild = payload.get("reason") == "reprocess" or publication is not None
        embedder = for_set(ctx.registry, ctx.slug, active)
        await ctx.progress({"stage": "chunk", "fraction": 0.25})
        title, _ = resolve_title(
            source.title,
            source.metadata,
            extracted.text,
            extracted.metadata,
            origin_uri=source.origin_uri,
            final_url=fetched_metadata.get("final_url"),
        )
        passages = (
            []
            if unchanged and not rebuild
            else await asyncio.to_thread(
                chunk_text,
                extracted.text,
                title,
                extracted.structure,
                max_input_tokens=embedder.max_input_tokens,
                prefix=getattr(embedder, "document_prefix", "passage: "),
            )
        )
        embeddings = []
        embedding_seconds, warmup_seconds = 0.0, 0.0
        if passages:
            # Report a warm-up probe separately; pooled sessions may already be warm.
            warmup = time.perf_counter()
            await embedder.embed_documents(["warm up"])
            warmup_seconds = time.perf_counter() - warmup
        for offset in range(0, len(passages), settings.embedding_batch_size):
            await ctx.progress(
                {
                    "stage": "embed",
                    "fraction": 0.3 + 0.6 * offset / len(passages),
                    "completed": offset,
                    "total": len(passages),
                    "warmup_seconds": warmup_seconds,
                }
            )
            batch = passages[offset : offset + settings.embedding_batch_size]
            begin = time.perf_counter()
            result = await embedder.embed_documents(
                [
                    embedding_text(
                        c.text_content,
                        title,
                        c.heading_path,
                        c.anchor,
                        max_input_tokens=embedder.max_input_tokens,
                        prefix=getattr(embedder, "document_prefix", "passage: "),
                    )
                    for c in batch
                ]
            )
            embedding_seconds += time.perf_counter() - begin
            if any(result.truncation_flags):
                raise JobInputError(
                    "Chunker exceeded the embedding input window; reprocess after fixing chunking"
                )
            embeddings.extend(result)
        await ctx.progress({"stage": "save", "fraction": 0.95})
        async with ctx.connection() as conn, transaction(conn):
            current = await ingestion.fence(conn, ctx.job)
            if current is None:
                return {"superseded": True}
            if publication:
                current = publish.overlay(current, publication)
            supplied = current.metadata.get("extraction")
            extracted.structure["extraction"] = (
                supplied
                if isinstance(supplied, dict) and supplied.get("by")
                else extracted.metadata["extraction"]
            )
            if not unchanged or rebuild:
                if payload.get("raw_sha256") is None:
                    raw_hash = (await blobs.put(conn, data, extracted.media_type)).sha256
                    await ingestion.retain_raw(conn, ctx.job.id, raw_hash)
                elif raw_hash:
                    await ingestion.raw_media_type(conn, raw_hash, extracted.media_type)
            result = await sources.add_version(
                conn,
                source.id,
                extracted.text,
                passages,
                structure=extracted.structure,
                raw_sha256=raw_hash,
                extractor=extracted.extractor,
                token_estimate=estimate_tokens(extracted.text),
                embeddings=embeddings if passages else None,
                embedding_set_id=active.id,
                replace_chunks=rebuild,
            )
            if result.changed or rebuild:
                final_title, final_origin = resolve_title(
                    current.title,
                    current.metadata,
                    extracted.text,
                    extracted.metadata,
                    origin_uri=current.origin_uri,
                    final_url=fetched_metadata.get("final_url"),
                )
                metadata = {
                    **current.metadata,
                    **extracted.metadata,
                    **fetched_metadata,
                    "title_origin": final_origin,
                }
                if result.changed and payload.get("reason") != "reprocess" and raw_hash:
                    metadata["last_checked_sha256"] = raw_hash
                if isinstance(supplied, dict) and supplied.get("by"):
                    # A producer that converted the original itself (for example OCR done by a
                    # Joplin client) has recorded how the text was obtained. Reading that text
                    # back here is not a new extraction method, so its record stays.
                    metadata["extraction"] = supplied
                if ratio is None:
                    metadata.pop("han_ratio", None)
                else:
                    metadata["han_ratio"] = ratio
                await sources.update(
                    conn,
                    source.id,
                    SourcePatch(
                        media_type=extracted.media_type,
                        origin_uri=current.origin_uri,
                        title=final_title,
                        metadata=metadata,
                    ),
                    preserve_title_origin=True,
                )
            if publication:
                await publish.applied(conn, ctx.job, result, previous=current)
            await ingest_ocr.clear(conn, source.id)
            # A no-change fetch may have entirely different bytes and extraction
            # provenance. Rebuild only from the retained original, in a separate job.
            # Check after taking the final fence, even if this attempt was already
            # running when the reprocess arrived. Commit both decisions together.
            follow_up = None
            if not result.changed and not rebuild:
                actor = await ingestion.deferred_reprocess_actor(conn, ctx.job.id)
                if actor is not None:
                    follow_up = await service.reprocess(conn, source.id, actor)
        await ctx.progress({"stage": "ready", "fraction": 1.0})
        return {
            **result.model_dump(),
            **({"reprocess_job_id": follow_up.id} if follow_up else {}),
            "raw_sha256": raw_hash,
            "reprocessed": rebuild,
            "elapsed_seconds": time.perf_counter() - started,
            "embedding_seconds": embedding_seconds,
            "warmup_seconds": warmup_seconds,
            "passages_per_second": len(passages) / embedding_seconds if embedding_seconds else 0,
        }
    except jobs.LeaseLost:
        raise
    except Exception as exc:
        if publication and isinstance(exc, (PublishedTextTooLarge, UnsupportedMedia)):
            # Reuse the terminal-attempt convention used by the studio handlers.
            ctx.job.max_attempts = ctx.job.attempts
        async with ctx.connection() as conn, transaction(conn):
            if await ingestion.fence(conn, ctx.job) is not None:
                if publication:
                    await publish.failed_attempt(
                        conn,
                        ctx.job,
                        "input_too_large"
                        if isinstance(exc, PublishedTextTooLarge)
                        else "unsupported_media"
                        if isinstance(exc, UnsupportedMedia)
                        else "extraction_failed"
                        if isinstance(exc, ExtractionError)
                        else "processing_failed",
                    )
                await sources.set_status(
                    conn,
                    payload["source_id"],
                    "ready"
                    if publication and source is not None and source.current_version
                    else "failed",
                    public_failure(exc)[:900],
                )
        raise
