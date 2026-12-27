"""Failures during model generation, resumption and reuse of a prior run."""

import json
from typing import Any

import pytest
from answer_data import seed
from learn_support import Sandbox, run

from glm.db.sql import one, transaction
from glm.learn import model, stages
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.store import learn

MARKER = "synthetic_learning_marker"
QUESTION = "Generated question or answer failed verification against passage"
GUIDE = "Guide response has invalid field types or is empty"


async def test_verification_recorded_once(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await seed(db.registry, db.slug, [("One", "The number is seven.")])

    async def invalid(*args: object) -> str:
        return json.dumps({"question": "Which number?", "answer": MARKER})

    monkeypatch.setattr(model, "complete", invalid)
    result = await run(
        db, Policy(watches=False, gaps=False, guides=False, overview=False, digest=False)
    )
    async with db.connection() as conn:
        item = await one(conn, "select chunk_id,last_error from learn_questions")
        assert item is not None
        cached = await learn.checkpoint(conn, "model_failures", "question:" + item["chunk_id"])
        assert cached is not None
    assert item["last_error"] == QUESTION
    assert f"question {item['chunk_id']}: {QUESTION}" in result["report"]["errors"]
    assert MARKER not in str(result) + str(cached)
    warnings = [r for r in caplog.records if r.name == "glm.jobs.errors" and r.exc_info]
    assert len(warnings) == 1 and warnings[0].exc_info
    assert isinstance(warnings[0].exc_info[1], model.VerificationError)


async def test_reuse_model_failure_after_upgrade(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await seed(db.registry, db.slug, [("One", "The number is seven.")])
    calls = 0

    async def invalid(*args: object) -> str:
        nonlocal calls
        calls += 1
        return '{"summary": 42}'

    monkeypatch.setattr(model, "complete", invalid)
    policy = Policy(watches=False, gaps=False, quality=False, overview=False, digest=False)
    await run(db, policy)
    async with db.connection() as conn, transaction(conn):
        row = await one(
            conn,
            "select operation_key,result from learn_checkpoints where owner_id='model_failures'",
        )
        assert row is not None
        key = row["operation_key"]
        entry = row["result"]
        assert entry["error"] == GUIDE
        await learn.save_model_failure(
            conn, key, {**entry, "error": "ORA-12541: " + MARKER, "reply": MARKER}
        )
    caplog.clear()
    result = await run(db, policy)
    async with db.connection() as conn:
        copied = await learn.checkpoint(conn, result["id"], "model:" + key)
        assert copied is not None
    assert MARKER not in str(copied) + str(result)
    assert copied["error"] == "Background operation failed (ModelError)"
    assert copied["error"] in result["report"]["errors"]
    assert not any(r.name == "glm.jobs.errors" for r in caplog.records)
    async with db.connection() as conn, transaction(conn):
        await learn.save_model_failure(conn, key, entry)
    retry = await run(db, policy)
    assert any(s.endswith(": " + GUIDE) for s in retry["report"]["errors"])
    assert calls == 1


async def test_resumed_model_failure_and_unrelated_checkpoint(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def resume(runtime: Runtime, run: dict[str, Any]) -> dict[str, Any]:
        if learn.STAGES[run["stage"]] == "quality":
            old = {"failed": True, "error": QUESTION + " (reply: " + MARKER + ")", "reply": MARKER}
            await runtime.save("model:probe", old)
            await runtime.save("model:earlier", old)
            await runtime.save("model:success", {"summary": "ok", "error": MARKER})
            with pytest.raises(model.ModelItemError) as failure:
                await model.generate(runtime, "probe", "question", {})
            return {"errors": [str(failure.value)]}
        return {}

    monkeypatch.setattr(stages, "execute_stage", resume)
    result = await run(
        db, Policy(watches=False, gaps=False, guides=False, overview=False, digest=False)
    )
    async with db.connection() as conn:
        resumed = await learn.checkpoint(conn, result["id"], "model:probe")
        assert resumed is not None
    assert MARKER not in str(resumed) + str(result)
    assert result["report"]["errors"] == ["Background operation failed (ModelError)"]
