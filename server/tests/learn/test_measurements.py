"""Opt-in reproducible workload measurement, using the ordinary ingestion and learning jobs."""

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from learn_support import Sandbox, run, work

from glm.db.sql import execute, one, rows, transaction
from glm.dto import SourceCreate, now
from glm.ingest import service as ingest
from glm.learn.settings import Policy
from glm.store import learn, learn_content

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.skipif(not os.getenv("GLM_LEARN_MEASURE"), reason="opt-in workload measurement")
async def test_sixteen_document_backlog(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    root = ROOT
    # Keep the measured sixteen-document corpus stable as other features add guides.
    names = (
        "API.md",
        "ARCHITECTURE.md",
        "CLOUD.md",
        "CONNECT.md",
        "DEVELOPMENT.md",
        "EVALUATION.md",
        "NOTES-EDITOR.md",
        "notes-editor-licenses.md",
    )
    docs = [root / "docs" / name for name in names]
    docs += sorted((root / "docs/research").glob("*.md")) + [root / "web/DESIGN.md"]
    assert len(docs) == 16
    async with db.connection() as conn, transaction(conn):
        for path in docs:
            await ingest.create(
                conn,
                SourceCreate(kind="file", title=path.name, media_type="text/markdown"),
                path.read_bytes(),
            )
    await work(db)
    async with db.connection() as conn:
        size = await one(conn, "select count(*) passages,sum(token_estimate) tokens from chunks")
    print("CORPUS", json.dumps({"files": [str(p.relative_to(root)) for p in docs], **(size or {})}))
    base = now()
    totals = {"model_calls": 0, "model_tokens": 0}
    for day in range(1, 31):
        monkeypatch.setattr(learn, "now", lambda day=day: base + timedelta(days=day))
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update learn_checkpoints set updated_at=systimestamp-interval '2' day "
                "where owner_id='model_failures'",
            )
        result = await run(
            db, Policy(language="en", watches=False, gaps=False, quality=False, digest=False)
        )
        async with db.connection() as conn:
            usage = await learn.usage(conn)
            progress = await learn_content.backlog_summary(conn, Policy())
            overview = await learn_content.overview(conn)
            failures = await rows(
                conn,
                "select operation_key,result from learn_checkpoints "
                "where owner_id='model_failures'",
            )
        for key in totals:
            totals[key] += usage.get(key, 0)
        print(
            "DAY",
            json.dumps(
                {
                    "day": day,
                    "state": result["state"],
                    "usage": usage,
                    "backlog": progress,
                    "overview": bool(overview),
                    "errors": result["report"].get("errors", []),
                }
            ),
            flush=True,
        )
        if failures:
            print("FAILURES", json.dumps(failures), flush=True)
        if progress["guides_done"] == 16 and overview:
            print("TOTAL", json.dumps({"days": day, **totals}), flush=True)
            break
    else:
        pytest.fail("Backlog did not finish in 30 simulated days")
