"""Deterministic hash vectors for tests, with no language-semantic claims."""

import hashlib
import math

from glm.dto import Vector
from glm.embed.budget import MAX_INPUT_TOKENS, EmbeddingBatch


class FakeEmbedder:
    max_input_tokens = MAX_INPUT_TOKENS
    provider = "fake"
    model = "deterministic-sha256-v1"

    def __init__(self, dims: int = 384) -> None:
        if dims < 1:
            raise ValueError("dims must be positive")
        self.dims = dims

    def _embed(self, text: str) -> Vector:
        raw = hashlib.shake_256(text.encode()).digest(self.dims * 2)
        values = [
            int.from_bytes(raw[i : i + 2], "little") / 32767.5 - 1 for i in range(0, len(raw), 2)
        ]
        norm = math.sqrt(sum(v * v for v in values))
        return [v / norm for v in values]

    async def embed_documents(self, texts: list[str]) -> EmbeddingBatch:
        return EmbeddingBatch([self._embed(text) for text in texts], [False] * len(texts))

    async def embed_query(self, text: str) -> Vector:
        return self._embed(text)
