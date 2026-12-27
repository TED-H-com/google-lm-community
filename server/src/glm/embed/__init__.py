"""Factory for a notebook's active embedding set."""

from glm.db.registry import DatabaseRegistry
from glm.dto import EmbeddingSet
from glm.embed.base import Embedder
from glm.embed.budget import EmbeddingBatch, estimate_tokens
from glm.embed.fake import FakeEmbedder
from glm.embed.oracle import OracleOnnxEmbedder
from glm.store.vectors import active


async def for_notebook(registry: DatabaseRegistry, slug: str) -> Embedder:
    async with registry.connection(slug) as conn:
        item = await active(conn)
    return for_set(registry, slug, item)


def for_set(registry: DatabaseRegistry, slug: str, item: EmbeddingSet) -> Embedder:
    """Bind to a captured set, ignoring rebuild bookkeeping in its parameters."""
    if item.provider == "fake":
        return FakeEmbedder(item.dims)
    if item.provider == "oracle_onnx":
        params = {k: v for k, v in item.params.items() if k not in {"reembed_job", "previous_set"}}
        return OracleOnnxEmbedder(registry, slug, item.model, **params)
    raise ValueError(f"Unknown embedder provider: {item.provider}")


__all__ = [
    "Embedder",
    "EmbeddingBatch",
    "estimate_tokens",
    "FakeEmbedder",
    "OracleOnnxEmbedder",
    "for_notebook",
]
