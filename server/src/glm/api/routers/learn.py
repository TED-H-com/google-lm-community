"""Notebook-local learning API. Network and model work only occurs in jobs."""

from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from fastapi import APIRouter, Query, Response

from glm.api.deps import DB, ReadActor, WriteActor
from glm.dto import RequestBody
from glm.learn import search
from glm.learn.settings import Policy, RunInput, WatchInput
from glm.store import learn, learn_content, sources

router = APIRouter(prefix="/notebooks/{nb}")
Limit = Annotated[int, Query(ge=1, le=200)]


def _redact_url_query(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    query = "&".join(f"{k}=<redacted>" for k, _ in pairs) if pairs else "<redacted>"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _redact_watch(item: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(item.get("config") or {})
    if isinstance(cfg.get("target"), str):
        cfg["target"] = _redact_url_query(cfg["target"])
    if isinstance(cfg.get("url_prefix"), str):
        cfg["url_prefix"] = _redact_url_query(cfg["url_prefix"])
    return {**item, "config": cfg}


@router.get("/watches")
async def watches(
    conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> dict[str, Any]:
    page = await learn.listing(conn, "watches", limit=limit, cursor=cursor)
    if actor not in {"user:owner", "user:local"}:
        page = {**page, "items": [_redact_watch(w) for w in page["items"]]}
    return page


@router.post("/watches", status_code=201)
async def add_watch(body: WatchInput, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return await learn.add_watch(conn, body)


@router.put("/watches/{watch_id}")
async def update_watch(
    watch_id: str, body: WatchInput, conn: DB, actor: WriteActor
) -> dict[str, Any]:
    return await learn.update_watch(conn, watch_id, body)


@router.delete("/watches/{watch_id}", status_code=204)
async def delete_watch(watch_id: str, conn: DB, actor: WriteActor) -> Response:
    await learn.remove_watch(conn, watch_id)
    return Response(status_code=204)


@router.post("/watches/{watch_id}/run", status_code=202)
async def watch_run(watch_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return (await learn.request_run(conn, RunInput(watch_id=watch_id), actor)).model_dump(
        mode="json"
    )


@router.get("/inbox")
async def inbox(
    conn: DB,
    actor: ReadActor,
    state: Literal["new", "accepted", "rejected", "expired"] | None = "new",
    limit: Limit = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    return await learn.listing(conn, "inbox", state, limit, cursor)


@router.post("/inbox/{candidate_id}/accept", status_code=202)
async def accept(candidate_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return await learn.accept(conn, candidate_id)


@router.post("/inbox/{candidate_id}/reject")
async def reject(candidate_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return await learn.reject(conn, candidate_id)


@router.get("/gaps")
async def gaps(
    conn: DB,
    actor: ReadActor,
    state: Literal[
        "open", "searching", "candidates", "source_added", "answered", "resolved", "dismissed"
    ]
    | None = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    return await learn.listing(conn, "gaps", state, limit, cursor)


class GapPatch(RequestBody):
    state: Literal["open", "dismissed"]


@router.patch("/gaps/{gap_id}")
async def patch_gap(gap_id: str, body: GapPatch, conn: DB, actor: WriteActor) -> dict[str, Any]:
    await learn.lock(conn)
    await learn.get(conn, "gaps", gap_id)
    return await learn.gap_state(conn, gap_id, body.state)


@router.get("/sources/{source_id}/guide")
async def guide(
    source_id: str, conn: DB, actor: ReadActor, version: int | None = None
) -> dict[str, Any]:
    if not await sources.get(conn, source_id):
        raise KeyError(source_id)
    row = await learn_content.guide(conn, source_id, version)
    err = None if row else await learn_content.guide_error(conn, source_id, version)
    return {"guide": row, **({"error": err} if err else {})}


@router.get("/learn/overview")
async def overview(conn: DB, actor: ReadActor) -> dict[str, Any]:
    return {"overview": await learn_content.overview(conn)}


@router.get("/quality")
async def quality(
    conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> dict[str, Any]:
    return await learn.listing(conn, "quality", limit=limit, cursor=cursor)


@router.get("/learn/settings", response_model=Policy)
async def settings(conn: DB, actor: ReadActor) -> Policy:
    return await learn.policy(conn)


@router.put("/learn/settings", response_model=Policy)
async def configure(body: Policy, conn: DB, actor: WriteActor) -> Policy:
    return await learn.configure(conn, body)


@router.post("/learn/run", status_code=202)
async def start(body: RunInput, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return (await learn.request_run(conn, body, actor)).model_dump(mode="json")


@router.get("/learn/runs")
async def runs(
    conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> dict[str, Any]:
    return await learn.listing(conn, "runs", limit=limit, cursor=cursor)


@router.get("/learn/status")
async def status(conn: DB, actor: ReadActor) -> dict[str, Any]:
    pol = await learn.policy(conn)
    return {
        "settings": pol.model_dump(),
        "scheduled": await learn.is_scheduled(conn),
        "schedule": await learn.schedule_status(conn),
        "search_configured": search.has_provider(),
        "backlog": await learn_content.backlog_summary(conn, pol),
        "usage": await learn.usage(conn),
        "runs": await learn.listing(conn, "runs", limit=10),
    }


@router.get("/learn/digests/{source_id}")
async def digest_source(source_id: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    return await learn_content.digest_text(conn, source_id)


@router.get("/learn/evidence/{source_id}")
async def evidence(
    source_id: str, conn: DB, actor: ReadActor, version: int, start: int, end: int
) -> dict[str, Any]:
    return await learn_content.evidence(conn, source_id, version, start, end)
