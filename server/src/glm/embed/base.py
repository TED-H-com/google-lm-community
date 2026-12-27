"""Embedding protocol: no transaction may remain open while waiting on an external provider."""

from typing import Protocol

from glm.dto import Vector
from glm.embed.budget import EmbeddingBatch


class Embedder(Protocol):
    provider: str
    model: str
    dims: int
    max_input_tokens: int

    async def embed_documents(self, texts: list[str]) -> EmbeddingBatch: ...
    async def embed_query(self, text: str) -> Vector: ...
