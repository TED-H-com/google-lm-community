"""Load through the ordinary ingestion queue and bounded worker ticks."""

import asyncio
import mimetypes
import time
from typing import Any

from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.evaluate.dataset import CorpusError, Dataset
from glm.ingest.service import create
from glm.jobs.worker import Worker
from glm.store import evaluate


class SingleNotebookRegistry(DatabaseRegistry):
    """A worker invoked by eval build must never poll the operator's other notebooks."""

    def __init__(self, registry: DatabaseRegistry, slug: str) -> None:
        super().__init__(registry.settings)
        self.parent, self.slug = registry, slug

    async def entries(self) -> dict[str, DatabaseConfig]:
        return {self.slug: (await self.parent.entries())[self.slug]}

    def _registry_version(self) -> int:
        return self.parent._registry_version()


async def inventory(
    registry: DatabaseRegistry, slug: str, dataset: Dataset
) -> dict[str, dict[str, Any]]:
    async with registry.connection(slug) as conn:
        rows = await evaluate.inventory(conn)
    result = {}
    for row in rows:
        tag = row["metadata"].get("evaluation", {})
        if not tag or tag.get("fingerprint") != dataset.fingerprint():
            raise CorpusError("Notebook contains sources outside this exact evaluation dataset")
        key = tag["document"]
        if key in result:
            raise CorpusError(f"Duplicate stored evaluation document: {key}")
        if row["status"] != "ready":
            raise CorpusError(f"{key}: ingestion is {row['status']}")
        result[key] = row
    if set(result) != {d.id for d in dataset.documents}:
        raise CorpusError("Stored document set does not match dataset; run glm eval build")
    for d in dataset.documents:
        if result[d.id]["provenance"] != d.provenance:
            raise CorpusError(f"{d.id}: stored provenance differs from manifest")
    dataset.check({key: row["text"] for key, row in result.items()})
    return result


async def build(registry: DatabaseRegistry, slug: str, dataset: Dataset) -> dict[str, Any]:
    dataset.check()
    digest = dataset.fingerprint()
    started = time.perf_counter()
    async with registry.connection(slug) as conn:
        existing = await evaluate.inventory(conn)
    found = {}
    for row in existing:
        tag = row["metadata"].get("evaluation", {})
        if tag.get("fingerprint") != digest or tag.get("document") in found:
            raise CorpusError(
                "Build requires an empty notebook, or a partial build of this dataset"
            )
        found[tag["document"]] = row
    if set(found) - {d.id for d in dataset.documents}:
        raise CorpusError("Unexpected document in partial build")
    # Short per-source writes; extraction/embedding run only after the transaction exits.
    for doc in dataset.documents:
        if doc.id in found:
            continue
        async with registry.connection(slug) as conn, transaction(conn):
            await create(
                conn,
                SourceCreate(
                    kind="file",
                    title=doc.title,
                    provenance=doc.provenance,
                    media_type=mimetypes.guess_type(doc.path)[0] or "text/markdown",
                    metadata={
                        "filename": doc.path,
                        "evaluation": {"document": doc.id, "fingerprint": digest},
                    },
                    created_by="eval:build",
                ),
                dataset.path(doc).read_bytes(),
            )
    scoped = SingleNotebookRegistry(registry, slug)
    worker = Worker(scoped)
    try:
        async with asyncio.timeout(3600):
            for _ in range(len(dataset.documents) + 4):
                await worker.tick()
                tasks = list(worker.tasks[slug])
                if tasks:
                    await asyncio.gather(*tasks)
                async with registry.connection(slug) as conn:
                    pending = await evaluate.build_jobs(conn)
                failures = [r for r in pending if r["last_error"] and r["state"] != "succeeded"]
                if failures:
                    raise CorpusError(f"Ingestion failed: {failures[0]['last_error']}")
                if len(pending) == len(dataset.documents) and all(
                    r["state"] == "succeeded" for r in pending
                ):
                    break
                if not tasks:
                    raise CorpusError("Ingestion made no progress; inspect the source jobs")
            else:
                raise CorpusError("Ingestion did not complete within the worker tick limit")
    finally:
        worker.stop()
        await worker.drain()
        await scoped.close()
    await inventory(registry, slug, dataset)
    return {
        "documents": len(dataset.documents),
        "fingerprint": digest,
        "elapsed_seconds": time.perf_counter() - started,
        "jobs": [{"state": r["state"], "result": r["result"]} for r in pending],
    }
