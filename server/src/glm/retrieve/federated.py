"""Federated retrieval across readable notebooks with equal-rank reciprocal rank fusion."""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal

import oracledb
from fastapi import Request
from pydantic import Field, model_validator

from glm.answer.service import Answers
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.usage import record_usage
from glm.asyncio_tools import cancel_tasks
from glm.auth import grants
from glm.db.registry import DatabaseConfig, MissingNotebookConfiguration
from glm.db.sql import session_limit
from glm.dto import DTO, RequestBody
from glm.research.scope import NotebookSearchStatus as NotebookSearchStatus
from glm.retrieve.types import Hit, SearchRequest

logger = logging.getLogger(__name__)

FANOUT_LIMIT = 4
NOTEBOOK_DEADLINE_SECONDS = 10.0
REQUEST_BUDGET_SECONDS = 30.0
RRF_CONSTANT = 60
MAX_NOTEBOOKS = 64


class FederatedSearchRequest(RequestBody):
    query: str = Field(
        min_length=1,
        max_length=16000,
        description="Words or a question to find across readable notebooks; mixed zh/en supported.",
    )
    notebooks: list[str] | None = Field(
        default=None,
        max_length=MAX_NOTEBOOKS,
        description=(
            "Optional list of unique notebook slugs to search (at most 64). "
            "Omit to use scope and readable grants. An empty list searches none."
        ),
    )
    scope: Literal["default", "all"] = "default"
    k: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum number of fused passages to return (1-100).",
    )
    mode: Literal["hybrid", "vector", "text"] = Field(
        default="hybrid",
        description="Retrieval mode within each notebook: hybrid, vector or text.",
    )
    include_derived: bool = Field(
        default=False,
        description="Include model-written context; derived content is never independent evidence.",
    )
    include_curated: bool = Field(
        default=True,
        description=(
            "Include approved derived sources (such as curated notes and synthesis "
            "documents). Set false with include_derived=false for original evidence only."
        ),
    )

    @model_validator(mode="after")
    def _validate_request(self) -> "FederatedSearchRequest":
        if not self.query.strip():
            raise ValueError("query must not be blank")
        if self.notebooks is not None:
            if any(not s or not s.strip() or s != s.strip() for s in self.notebooks):
                raise ValueError("notebooks must contain non-empty slugs")
            if len(set(self.notebooks)) != len(self.notebooks):
                raise ValueError("notebooks must be unique")
        return self


class FusionRule(DTO):
    rule: Literal["notebook_rrf"] = "notebook_rrf"
    constant: int = RRF_CONSTANT


class FederatedSearchItem(DTO):
    notebook: str
    rank: int
    local_rank: int
    fusion_score: float
    hit: Hit
    citation_uri: str


class FederatedSearchResult(DTO):
    query: str
    mode: Literal["hybrid", "vector", "text"]
    fusion: FusionRule = Field(default_factory=FusionRule)
    items: list[FederatedSearchItem]
    next_cursor: str | None = None
    notebooks: list[NotebookSearchStatus]
    unchecked: int = 0
    partial: bool = False


def citation_uri(notebook: str, hit: Hit) -> str:
    chunk = hit.chunk
    return (
        f"glm://{notebook}/passages/{chunk.source_id}/{chunk.version}/"
        f"{chunk.char_start}-{chunk.char_end}"
    )


def fuse_notebook_hits(
    results_by_notebook: dict[str, list[Hit]], k: int
) -> list[FederatedSearchItem]:
    candidates: list[tuple[tuple[Any, ...], str, int, float, Hit]] = []
    for notebook, hits in results_by_notebook.items():
        for local_rank, hit in enumerate(hits, start=1):
            raw_score = 1.0 / (RRF_CONSTANT + local_rank)
            fusion_score = round(raw_score, 10)
            chunk = hit.chunk
            sort_key = (
                -raw_score,
                -hit.score,
                notebook,
                chunk.source_id,
                chunk.version,
                chunk.char_start,
                chunk.char_end,
                chunk.id,
            )
            candidates.append((sort_key, notebook, local_rank, fusion_score, hit))
    candidates.sort(key=lambda item: item[0])
    items: list[FederatedSearchItem] = []
    for rank, (_, notebook, local_rank, fusion_score, hit) in enumerate(candidates[:k], start=1):
        items.append(
            FederatedSearchItem(
                notebook=notebook,
                rank=rank,
                local_rank=local_rank,
                fusion_score=fusion_score,
                hit=hit,
                citation_uri=citation_uri(notebook, hit),
            )
        )
    return items


def on_request(slug: str, entries: dict[str, DatabaseConfig]) -> bool:
    return slug in entries and entries[slug].federation == "on_request"


async def execute_federated_search(
    answers: Answers,
    req: FederatedSearchRequest,
    *,
    readable_slugs: Iterable[str],
    unchecked: int = 0,
    deadline: float | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    queries: list[str] | None = None,
    read_tokens: dict[str, str] | None = None,
    on_search: Callable[[str], None] | None = None,
) -> FederatedSearchResult:
    effective_deadline = (
        deadline if deadline is not None else (time.monotonic() + REQUEST_BUDGET_SECONDS)
    )
    readable_set = set(readable_slugs)
    if req.notebooks is None:
        selected = sorted(readable_set)
    else:
        selected = sorted(slug for slug in req.notebooks if slug in readable_set)

    if not selected:
        return FederatedSearchResult(
            query=req.query,
            mode=req.mode,
            items=[],
            notebooks=[],
            unchecked=unchecked,
            partial=bool(unchecked > 0),
        )

    reg = answers.registry
    entries = await reg.entries()
    skipped: list[NotebookSearchStatus] = []
    if req.notebooks is None and req.scope == "default":
        skipped = [
            NotebookSearchStatus(notebook=slug, status="skipped", reason="on_request")
            for slug in selected
            if on_request(slug, entries)
        ]
        skipped_slugs = {s.notebook for s in skipped}
        selected = [slug for slug in selected if slug not in skipped_slugs]
    sem = asyncio.Semaphore(FANOUT_LIMIT)
    db_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
    capacity_failures: set[str] = set()
    local_request = SearchRequest(
        query=req.query,
        k=req.k,
        mode=req.mode,
        include_derived=req.include_derived,
        include_curated=req.include_curated,
        expand=False,
        expand_neighbors=0,
    )

    async def _search_one(slug: str) -> tuple[NotebookSearchStatus, list[Hit]]:
        try:
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                return (
                    NotebookSearchStatus(notebook=slug, status="timeout", code="search_timeout"),
                    [],
                )
            key = grants.db_identity(slug, entries.get(slug))
            async with db_locks[key], sem:
                remaining = effective_deadline - time.monotonic()
                if remaining <= 0:
                    return (
                        NotebookSearchStatus(
                            notebook=slug, status="timeout", code="search_timeout"
                        ),
                        [],
                    )
                async with asyncio.timeout(min(NOTEBOOK_DEADLINE_SECONDS, remaining)):
                    info = await reg.probe(slug, include_counts=False)
                    if info.state != "ready":
                        if session_limit(info.error):
                            capacity_failures.add(slug)
                        return (
                            NotebookSearchStatus(
                                notebook=slug,
                                status="unavailable",
                                code="notebook_unavailable",
                            ),
                            [],
                        )
                    if on_search:
                        on_search(slug)
                    if queries is None:
                        res = await answers.search(slug, local_request)
                    else:
                        scoped = local_request.model_copy()
                        scoped._research = True
                        scoped._read_token = (read_tokens or {}).get(slug)
                        res = await answers.search(slug, scoped, queries=queries)
                    return (
                        NotebookSearchStatus(notebook=slug, status="ok", hits=len(res.hits)),
                        res.hits,
                    )
        except TimeoutError:
            return (
                NotebookSearchStatus(notebook=slug, status="timeout", code="search_timeout"),
                [],
            )
        except MissingNotebookConfiguration:
            return (
                NotebookSearchStatus(
                    notebook=slug, status="unavailable", code="notebook_configuration_unavailable"
                ),
                [],
            )
        except (oracledb.Error, OSError, KeyError) as exc:
            if session_limit(exc):
                capacity_failures.add(slug)
            logger.warning("Federated search unavailable on %s (%s)", slug, type(exc).__name__)
            return (
                NotebookSearchStatus(
                    notebook=slug, status="unavailable", code="notebook_unavailable"
                ),
                [],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if session_limit(exc):
                capacity_failures.add(slug)
            logger.warning("Federated search failed on %s (%s)", slug, type(exc).__name__)
            return (
                NotebookSearchStatus(notebook=slug, status="unavailable", code="search_failed"),
                [],
            )

    tasks = {slug: asyncio.create_task(_search_one(slug)) for slug in selected}
    disconnected = False
    pending: set[asyncio.Task[tuple[NotebookSearchStatus, list[Hit]]]] = set(tasks.values())
    try:
        while pending:
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                for t in pending:
                    t.cancel()
                break
            wait_timeout = min(remaining, 0.05) if is_disconnected is not None else remaining
            _, pending = await asyncio.wait(pending, timeout=wait_timeout)
            if pending and is_disconnected is not None and await is_disconnected():
                disconnected = True
                for t in pending:
                    t.cancel()
                break
    finally:
        still_running = await cancel_tasks(tasks.values(), slugs=tasks.keys())

    if disconnected:
        raise asyncio.CancelledError("Client disconnected during federated search")

    statuses: list[NotebookSearchStatus] = []
    hits_by_notebook: dict[str, list[Hit]] = {}
    for slug in selected:
        task = tasks[slug]
        if task in still_running or task in pending or not task.done() or task.cancelled():
            statuses.append(
                NotebookSearchStatus(notebook=slug, status="timeout", code="search_timeout")
            )
            continue
        exc = task.exception()
        if exc is not None:
            logger.warning("Federated search failed on %s (%s)", slug, type(exc).__name__)
            if isinstance(exc, TimeoutError):
                statuses.append(
                    NotebookSearchStatus(notebook=slug, status="timeout", code="search_timeout")
                )
            elif isinstance(exc, MissingNotebookConfiguration):
                statuses.append(
                    NotebookSearchStatus(
                        notebook=slug,
                        status="unavailable",
                        code="notebook_configuration_unavailable",
                    )
                )
            elif isinstance(exc, (oracledb.Error, OSError, KeyError)):
                statuses.append(
                    NotebookSearchStatus(
                        notebook=slug, status="unavailable", code="notebook_unavailable"
                    )
                )
            else:
                statuses.append(
                    NotebookSearchStatus(notebook=slug, status="unavailable", code="search_failed")
                )
            continue
        status, hits = task.result()
        statuses.append(status)
        if status.status == "ok":
            hits_by_notebook[slug] = hits

    if capacity_failures and not hits_by_notebook:
        raise DatabaseSessionLimit()
    items = fuse_notebook_hits(hits_by_notebook, req.k)
    partial = bool(unchecked > 0 or any(s.status != "ok" for s in statuses))
    return FederatedSearchResult(
        query=req.query,
        mode=req.mode,
        items=items,
        next_cursor=None,
        notebooks=sorted(statuses + skipped, key=lambda s: s.notebook),
        unchecked=unchecked,
        partial=partial,
    )


async def verify_search_bearer(request: Request) -> grants.GrantSurvey:
    deadline = getattr(request.state, "search_deadline", None)
    if deadline is None:
        deadline = time.monotonic() + REQUEST_BUDGET_SECONDS
        request.state.search_deadline = deadline
    survey = await grants.verify_bearer(request, deadline=deadline)
    readable = {slug: g for slug, g in survey.grants.items() if "read" in g.scopes}
    if not survey.privileged and not readable:
        raise APIError(403, "insufficient_scope", "Access token requires the read scope")
    return survey


async def search_http(
    request: Request,
    answers: Answers,
    body: FederatedSearchRequest,
    survey: grants.GrantSurvey | None = None,
) -> FederatedSearchResult:
    deadline = getattr(request.state, "search_deadline", None)
    if deadline is None:
        deadline = time.monotonic() + REQUEST_BUDGET_SECONDS
        request.state.search_deadline = deadline
    active_survey = survey if survey is not None else await verify_search_bearer(request)
    readable = {slug: g for slug, g in active_survey.grants.items() if "read" in g.scopes}

    def used(slug: str) -> None:
        grant = readable[slug]
        if grant.token is not None:
            record_usage(request, slug, grant.token)

    return await execute_federated_search(
        answers,
        body,
        readable_slugs=readable.keys(),
        unchecked=active_survey.unchecked,
        deadline=deadline,
        is_disconnected=request.is_disconnected,
        on_search=used,
    )
