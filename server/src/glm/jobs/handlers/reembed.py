"""Resumable new-set population; readers use the old set until atomic completion."""

from glm.db import models
from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.embed import FakeEmbedder, OracleOnnxEmbedder, estimate_tokens
from glm.ingest.chunk import embedding_text
from glm.ingest.settings import IngestSettings
from glm.jobs.context import JobContext
from glm.jobs.errors import JobInputError
from glm.jobs.registry import job_handler
from glm.store import ingestion, learn_content, vectors


@job_handler("notebook.reembed")
async def reembed(ctx: JobContext, payload: JsonObject) -> JsonObject:
    provider = payload.get("embedding", "oracle_onnx")
    if provider not in {"fake", "oracle_onnx"}:
        raise JobInputError("embedding must be oracle_onnx or fake")
    embedder = FakeEmbedder() if provider == "fake" else OracleOnnxEmbedder(ctx.registry, ctx.slug)
    async with ctx.connection() as conn:
        sets = await vectors.list_sets(conn)
        target = next((s for s in sets if s.params.get("reembed_job") == ctx.job.id), None)
        if target is None:
            old = await vectors.active(conn)
            if provider == "oracle_onnx" and not await models.present(conn):
                await models.load(conn, await models.fetch(ctx.registry.settings))
            target = await vectors.create_set(
                conn,
                provider,
                embedder.model,
                embedder.dims,
                {"reembed_job": ctx.job.id, "previous_set": old.id},
            )
        old_id = target.params["previous_set"]
    completed = 0
    while True:
        async with ctx.connection() as conn:
            done, total = await ingestion.embedding_progress(conn, target.id)
        await ctx.progress(
            {
                "stage": "reembed",
                "fraction": 0.1 + 0.85 * done / max(1, total),
                "completed": done,
                "total": total,
                "embedding_set_id": target.id,
            }
        )
        async with ctx.connection() as conn:
            batch = await ingestion.missing_embeddings(
                conn, target.id, IngestSettings().embedding_batch_size
            )
        if not batch:
            async with ctx.connection() as conn:
                gaps = await learn_content.missing_gap_embeddings(
                    conn, target.id, IngestSettings().embedding_batch_size
                )
            if gaps:
                gap_vectors = [await embedder.embed_query(gap["question"][:400]) for gap in gaps]
                async with ctx.connection() as conn, transaction(conn):
                    await learn_content.stage_gap_embeddings(
                        conn, target, [gap["id"] for gap in gaps], gap_vectors
                    )
                continue
            async with ctx.connection() as conn, transaction(conn):
                if await ingestion.finish_reembed(conn, target.id, old_id, ctx.job):
                    break
            continue
        inputs = [
            embedding_text(
                r["text_content"],
                r["source_title"],
                r["heading_path"],
                r.get("anchor"),
                max_input_tokens=embedder.max_input_tokens,
            )
            for r in batch
        ]
        if any(estimate_tokens("passage: " + t) > embedder.max_input_tokens for t in inputs):
            raise JobInputError(
                "Existing passage exceeds new model window; reprocess that source first"
            )
        result = await embedder.embed_documents(inputs)
        if any(result.truncation_flags):
            raise JobInputError("Re-embedding input exceeds model window")
        async with ctx.connection() as conn, transaction(conn):
            await ingestion.write_reembed_batch(conn, target.id, [r["id"] for r in batch], result)
        completed += len(batch)
    await ctx.progress({"stage": "cleanup", "fraction": 0.98, "embedding_set_id": target.id})
    async with ctx.connection() as conn:
        if any(s.id == old_id for s in await vectors.list_sets(conn)):
            try:
                await vectors.drop_set(conn, old_id)
            except KeyError:
                pass  # A worker's terminal-target cleanup removed it first.
    await ctx.progress({"stage": "ready", "fraction": 1.0, "embedding_set_id": target.id})
    return {"embedding_set_id": target.id, "embedded_this_attempt": completed}
