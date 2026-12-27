"""In-database E5 embeddings. Connections are acquired only for a bounded SQL batch."""

import warnings

from glm.db import embedding
from glm.db.models import MODEL_NAME
from glm.db.registry import DatabaseRegistry
from glm.dto import Vector
from glm.embed.budget import MAX_INPUT_TOKENS, EmbeddingBatch, estimate_tokens


class InputTruncatedWarning(UserWarning):
    pass


class OracleOnnxEmbedder:
    provider = "oracle_onnx"
    dims = 384
    max_input_tokens = MAX_INPUT_TOKENS

    def __init__(
        self,
        registry: DatabaseRegistry,
        slug: str,
        model: str = MODEL_NAME,
        *,
        document_prefix: str = "passage: ",
        query_prefix: str = "query: ",
        batch_size: int = 32,
    ) -> None:
        if not 1 <= batch_size <= 256:
            raise ValueError("batch_size must be 1..256")
        self.registry, self.slug, self.model = registry, slug, model
        self.document_prefix, self.query_prefix = document_prefix, query_prefix
        self.batch_size = batch_size

    def prepare(self, text: str, *, query: bool = False) -> str:
        """Prefix without discarding content; report possible model-side token truncation."""
        prefix = self.query_prefix if query else self.document_prefix
        prepared = prefix + text
        estimated = estimate_tokens(prepared)
        if estimated > self.max_input_tokens:
            warnings.warn(
                f"Embedding input estimates {estimated} tokens; the model may truncate "
                f"beyond {self.max_input_tokens} tokens",
                InputTruncatedWarning,
                stacklevel=2,
            )
        return prepared

    def query_sql(self, text: str, bind_name: str = "query_text") -> tuple[str, dict[str, str]]:
        """SQL fragment and prepared bind, suitable for embedding inside a retrieval statement."""
        return embedding.query_fragment(self.model, bind_name), {
            bind_name: self.prepare(text, query=True)
        }

    async def embed_documents(self, texts: list[str]) -> EmbeddingBatch:
        result: list[Vector] = []
        for offset in range(0, len(texts), self.batch_size):
            batch = [self.prepare(t) for t in texts[offset : offset + self.batch_size]]
            async with self.registry.connection(self.slug) as conn:
                result.extend(await embedding.embed_batch(conn, self.model, batch))
        return EmbeddingBatch(
            result,
            [estimate_tokens(self.document_prefix + t) > self.max_input_tokens for t in texts],
        )

    async def embed_query(self, text: str) -> Vector:
        async with self.registry.connection(self.slug) as conn:
            return (
                await embedding.embed_batch(conn, self.model, [self.prepare(text, query=True)])
            )[0]
