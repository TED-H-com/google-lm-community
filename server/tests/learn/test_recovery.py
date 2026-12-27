import pytest
from learn_support import Sandbox, run

from glm.db.sql import execute, one, transaction
from glm.dto import ChunkInput, SourceCreate, new_id, now
from glm.learn.settings import Policy
from glm.store import learn, learn_content, sources, vectors


async def test_hierarchical_guide_resumes_across_daily_budgets(db: Sandbox) -> None:
    passages = [f"Evidence {i} includes Unicode 😀𠮷.\n" for i in range(17)]
    position = 0
    chunks = []
    for passage in passages:
        chunks.append(
            ChunkInput(text_content=passage, char_start=position, char_end=position + len(passage))
        )
        position += len(passage)
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note", title="Long source"))
        await sources.add_version(conn, source.id, "".join(passages), chunks)
    config = Policy(
        gaps=False,
        overview=False,
        quality=False,
        digest=False,
        notifications=False,
        model_calls=1,
        guide_tokens=1000,
    )
    async with db.connection() as conn:
        batches = await learn_content.guide_batches(
            conn, source.id, 1, config.guide_tokens, title=source.title, language=config.language
        )
    assert len(batches) > 1
    result = {}
    for day in range(len(batches) + 1):
        if day:
            # Advance the budget day without sleeping or changing global wall time.
            async with db.connection() as conn, transaction(conn):
                await execute(conn, "delete from learn_daily")
        result = await run(db, config)
        async with db.connection() as conn:
            assert (await learn.usage(conn))["model_calls"] == 1
            parts = await learn_content.guide_parts(conn, source.id, 1)
            assert len(parts) == min(day + 1, len(batches))
    assert result["state"] == "completed"
    async with db.connection() as conn:
        guide = await learn_content.guide(conn, source.id)
        assert guide and guide["body"]["passages_covered"] == 17
        assert guide["body"]["key_points"]
        assert await one(conn, "select 1 n from learn_guide_reductions")


async def test_lowered_budget_applies_to_an_existing_run(db: Sandbox) -> None:
    snapshot = Policy(model_calls=10)
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, Policy(model_calls=0))
    async with db.connection() as conn, transaction(conn):
        with pytest.raises(learn.BudgetExceeded, match="model_calls"):
            await learn.reserve(conn, snapshot, {"model_calls": 1})


def test_invalid_timezone_is_a_validation_error() -> None:
    with pytest.raises(ValueError, match="IANA time zone"):
        Policy(timezone="not-a-timezone")


async def test_rejected_candidates_do_not_permanently_stop_gap_search(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        gap = await learn_content.observe_gap(
            conn,
            {"id": new_id(), "question": "Where is the evidence?", "gap": "", "created_at": now()},
            [1.0] * active.dims,
            active,
            0.9,
        )
        item = await learn.candidate(
            conn,
            url="https://example.org/rejected",
            title="Suggestion",
            snippet="",
            origin="gap",
            reason="gap_search",
            relevance=0.5,
            gap_id=gap["id"],
        )
        assert item
        await learn_content.searched_gap(conn, gap["id"])
        assert (await learn.get(conn, "gaps", gap["id"]))["state"] == "candidates"
        await learn.reject(conn, item["id"])
        await learn_content.housekeeping(conn, 30, 30, 10)
        assert (await learn.get(conn, "gaps", gap["id"]))["state"] == "open"
