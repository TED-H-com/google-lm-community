"""Public search contracts: offsets are Unicode code points, text is named `text`."""

from typing import Any, Literal

from pydantic import Field, PrivateAttr

from glm.dto import DTO, JsonObject, Provenance, RequestBody


class SearchRequest(RequestBody):
    # Only the server can request binding to a surveyed grant. None denotes owner.
    _research: bool = PrivateAttr(default=False)
    _read_token: str | None = PrivateAttr(default=None)
    query: str = Field(min_length=1, max_length=16000)
    k: int = Field(default=10, ge=1, le=100)
    mode: Literal["hybrid", "vector", "text"] = "hybrid"
    source_ids: list[str] | None = Field(default=None, max_length=500)
    kinds: list[str] | None = Field(default=None, max_length=50)
    include_derived: bool = True
    include_curated: bool = False
    expand: bool = False
    expand_neighbors: int = Field(default=0, ge=0, le=5)


class Chunk(DTO):
    id: str
    source_id: str
    version: int
    ordinal: int
    is_current: bool
    approved: bool = False
    text: str
    heading_path: str | None = None
    page_from: int | None = None
    page_to: int | None = None
    char_start: int
    char_end: int
    token_estimate: int | None = None
    table_header: dict[str, Any] | None = None


class SourceRef(DTO):
    id: str
    title: str | None = None
    kind: str
    provenance: Provenance
    approved: bool = False
    origin_uri: str | None = None
    media_type: str | None = None
    metadata: JsonObject = Field(default_factory=dict)


class QueryRank(DTO):
    query: str
    rank: int
    score: float
    vector_rank: int | None = None
    text_rank: int | None = None


class Hit(DTO):
    # Assigned by research retrieval on the same database session as the passage.
    _notebook: str | None = PrivateAttr(default=None)
    _notebook_id: str | None = PrivateAttr(default=None)
    # Stable ordering within equivalent title/origin/range ties; not an API field.
    _version_sha256: str = PrivateAttr(default="")
    chunk: Chunk
    source: SourceRef
    score: float
    vector_rank: int | None = None
    text_rank: int | None = None
    passage_text: str
    query_ranks: list[QueryRank] = Field(default_factory=list)


class SearchResult(DTO):
    query: str
    queries: list[str] = Field(default_factory=list)
    planning: dict | None = None
    mode: Literal["hybrid", "vector", "text"]
    hits: list[Hit]
    timing_ms: dict[str, float]
