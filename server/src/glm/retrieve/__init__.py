"""Rank distinct queries on one session, then fuse their ranked lists with RRF."""

import time
from weakref import WeakKeyDictionary

import oracledb

from glm.db import embedding
from glm.db.registry import DatabaseRegistry
from glm.db.sql import error_code
from glm.dto import EmbeddingSet
from glm.embed import FakeEmbedder, OracleOnnxEmbedder
from glm.llm.base import Turn
from glm.retrieve.planning import SearchPlanner
from glm.retrieve.text import oracle_query
from glm.retrieve.types import Hit, QueryRank, SearchRequest, SearchResult
from glm.store import browser, notebook, retrieval, vector_retry, vectors

_warmed: WeakKeyDictionary[DatabaseRegistry, set[tuple[str, int, int, str]]] = WeakKeyDictionary()


async def search(
    registry: DatabaseRegistry,
    slug: str,
    request: SearchRequest,
    *,
    queries: list[str] | None = None,
    planner: SearchPlanner | None = None,
    history: list[Turn] | None = None,
) -> SearchResult:
    planning = None
    if request.expand and queries is None:
        plan = await (planner or SearchPlanner(registry)).plan(slug, request, history)
        queries, planning = plan.queries, plan.model_dump()
    queries = list(dict.fromkeys(queries or [request.query]))
    if len(queries) > 2:
        raise ValueError("Search supports at most two distinct queries")
    # Read-only retry; do not replay planning or streamed generation.
    for attempt in range(2):
        try:
            result = await _search(registry, slug, request, queries)
            result.planning = planning
            if planning:
                result.timing_ms["planning_ms"] = planning["timing_ms"]
                result.timing_ms["total_ms"] += planning["timing_ms"]
            return result
        except oracledb.Error as exc:
            recoverable = bool(exc.args and getattr(exc.args[0], "isrecoverable", False))
            if attempt or (not recoverable and error_code(exc) not in {3113, 3114, 3135, 12537}):
                raise
    raise AssertionError("unreachable")


def _tie_key(hit: Hit) -> tuple[str, str, int, int, str, str]:
    return (
        hit.source.title or "",
        hit.source.origin_uri or "",
        hit.chunk.ordinal,
        hit.chunk.char_start,
        hit._version_sha256,
        hit.chunk.id,
    )


def fuse(lists: list[list[Hit]], queries: list[str], k: int) -> list[Hit]:
    combined: dict[str, Hit] = {}
    for query, hits in zip(queries, lists, strict=True):
        for rank, hit in enumerate(hits, 1):
            detail = QueryRank(
                query=query,
                rank=rank,
                score=hit.score,
                vector_rank=hit.vector_rank,
                text_rank=hit.text_rank,
            )
            if hit.chunk.id not in combined:
                combined[hit.chunk.id] = hit.model_copy(update={"score": 0.0, "query_ranks": []})
            combined[hit.chunk.id].query_ranks.append(detail)
    for value in combined.values():
        contributions = [
            (r.score if r.score > 0 else 1 / (60 + r.rank)) / (60 + r.rank)
            for r in value.query_ranks
        ]
        best = max(contributions)
        value.score = best + 0.01 * (sum(contributions) - best)
    return sorted(combined.values(), key=lambda hit: (-hit.score, *_tie_key(hit)))[:k]


async def _search(
    registry: DatabaseRegistry, slug: str, request: SearchRequest, queries: list[str]
) -> SearchResult:
    started = time.perf_counter()
    async with registry.connection(slug) as conn:
        active = await vectors.active(conn)

    async def run(item: EmbeddingSet) -> SearchResult:
        return await _search_set(registry, slug, request, queries, item, started)

    if request.mode == "text":
        return await run(active)
    _, result = await vector_retry.on_active_set(registry, slug, active, run)
    return result


async def _search_set(
    registry: DatabaseRegistry,
    slug: str,
    request: SearchRequest,
    queries: list[str],
    active: EmbeddingSet,
    started: float,
) -> SearchResult:
    embedding_started = time.perf_counter()
    prepared = []
    for query in queries:
        text_query = oracle_query(query)
        effective = request.model_copy(update={"query": query})
        if len(queries) > 1:
            effective.k = max(50, request.k * 4)
        if not text_query and request.mode == "hybrid":
            effective.mode = "vector"
        query_sql, query_vector = None, None
        if effective.mode != "text":
            if active.provider == "oracle_onnx":
                params = {
                    k: v
                    for k, v in active.params.items()
                    if k not in {"reembed_job", "previous_set"}
                }
                embedder = OracleOnnxEmbedder(registry, slug, active.model, **params)
                query_sql = embedder.query_sql(query)
            elif active.provider == "fake":
                query_vector = await FakeEmbedder(active.dims).embed_query(query)
            else:
                from glm.embed import for_notebook

                query_vector = await (await for_notebook(registry, slug)).embed_query(query)
        prepared.append((effective, text_query, query_sql, query_vector))
    embedding_ms = (time.perf_counter() - embedding_started) * 1000
    warmup_ms = 0.0
    lists = []
    async with registry.connection(slug) as conn:
        if request._research:
            # A slug can be rebound or a grant revoked during planning. Recheck
            # on the connection that will actually supply the text.
            if request._read_token is not None:
                token = await browser.session_token(conn, request._read_token)
                if token is None or "read" not in token.scopes:
                    raise KeyError("read grant")
            identity = await notebook.get(conn)
            if identity is None:
                raise KeyError("notebook")
            notebook_id = identity.id
        else:
            notebook_id = None
        if any(p[2] for p in prepared):
            sessions = _warmed.setdefault(registry, set())
            key = (slug, conn.session_id, conn.serial_num, active.model)
            if key not in sessions:
                warm_started = time.perf_counter()
                await embedding.embed_batch(conn, active.model, ["query: warmup"])
                warmup_ms = (time.perf_counter() - warm_started) * 1000
                if len(sessions) >= 512:
                    sessions.clear()
                sessions.add(key)
        sql_started = time.perf_counter()
        for effective, text_query, query_sql, query_vector in prepared:
            if effective.mode == "text" and not text_query:
                lists.append([])
                continue
            lists.append(
                await retrieval.search(conn, effective, active, text_query, query_sql, query_vector)
            )
    hits = fuse(lists, queries, request.k) if len(queries) > 1 else lists[0]
    if notebook_id:
        for hit in hits:
            hit._notebook, hit._notebook_id = slug, notebook_id
    if len(queries) == 1:
        for rank, hit in enumerate(hits, 1):
            hit.query_ranks = [
                QueryRank(
                    query=queries[0],
                    rank=rank,
                    score=hit.score,
                    vector_rank=hit.vector_rank,
                    text_rank=hit.text_rank,
                )
            ]
    return SearchResult(
        query=request.query,
        queries=queries,
        mode=prepared[0][0].mode,
        hits=hits,
        timing_ms={
            "embedding_ms": embedding_ms,
            "session_warmup_ms": warmup_ms,
            "search_ms": (time.perf_counter() - sql_started) * 1000,
            "total_ms": (time.perf_counter() - started) * 1000,
        },
    )
