"""Recompute planning language metadata from one retained Oracle source version."""

import asyncio
from typing import Any

from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import SourcePatch
from glm.ingest.planning_language import MARKER, language_signals
from glm.store import ingestion, sources

_MAX_CHARS = 1_000_000


async def refresh(registry: DatabaseRegistry, slug: str, source_id: str) -> dict[str, Any]:
    async with registry.connection(slug) as conn:
        source = await sources.get(conn, source_id)
        if source is None:
            raise KeyError(source_id)
        result = {"source_id": source_id, "version": source.current_version}
        if not source.enabled:
            return {**result, "status": "disabled"}
        if source.current_version is None:
            return {**result, "status": "no_content"}
        snapshot = await ingestion.version_identity(conn, source_id, source.current_version)
        if snapshot is None:
            return {**result, "status": "no_content"}
        if snapshot["char_count"] > _MAX_CHARS:
            return {**result, "status": "too_large", "max_chars": _MAX_CHARS}
        content = await ingestion.bounded_version_text(
            conn, source_id, snapshot["version"], snapshot["content_sha256"], _MAX_CHARS
        )
    if content is None:
        return {**result, "status": "changed"}
    ratio, mixed = await asyncio.to_thread(language_signals, content)

    # Compute outside the transaction. Recheck the current version under the source
    # lock and merge with the latest metadata so edits or another operator win safely.
    async with registry.connection(slug) as conn, transaction(conn):
        try:
            current = await ingestion.lock_source(conn, source_id)
        except KeyError:
            return {**result, "status": "changed"}
        if not current["enabled"] or current["current_version"] != snapshot["version"]:
            return {**result, "status": "changed"}
        check = await ingestion.version_identity(conn, source_id, snapshot["version"])
        if check is None or check["content_sha256"] != snapshot["content_sha256"]:
            return {**result, "status": "changed"}
        metadata = current["metadata"]
        # The default worker preserves existing metadata on edits. A v3 marker
        # can therefore describe an earlier version after Preview was turned off.
        if metadata.get(MARKER) is mixed and metadata.get("han_ratio") == ratio:
            return {**result, "status": "already_current"}
        if metadata.get(MARKER) != source.metadata.get(MARKER):
            return {**result, "status": "changed"}
        updated = {**metadata, MARKER: mixed}
        if ratio is None:
            updated.pop("han_ratio", None)
        else:
            updated["han_ratio"] = ratio
        await sources.update(conn, source_id, SourcePatch(metadata=updated))
    return {**result, "status": "updated", "mixed_prose": mixed}
