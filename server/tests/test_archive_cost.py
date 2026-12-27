"""Count real driver executions for the same user flows on main and the fenced build."""
# ruff: noqa: F811

import json
from pathlib import Path

import httpx
import pytest
from archive_support import fake_profiles
from conftest import Sandbox
from pydantic import SecretStr
from test_ingest_pipeline import work
from test_round1_measurements import statements  # noqa: F401

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.registry import DatabaseRegistry
from glm.db.sql import execute, one

BASE = "/api/v1/notebooks/test"


@pytest.mark.measure
async def test_four_flows(db: Sandbox, tmp_path: Path, monkeypatch, statements) -> None:  # noqa: F811
    profiles = fake_profiles(tmp_path)
    monkeypatch.setenv("GLM_MODELS_FILE", str(tmp_path / "models.toml"))
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("measurement-owner")
    db.registry.settings.readiness_ttl = 3600
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)

    def report(name: str) -> None:
        print(
            "FLOW_STATEMENTS",
            name,
            json.dumps(
                {
                    "total": len(statements),
                    "fence": sum(
                        "lock table archive_fence in share mode" in sql for _, sql, _ in statements
                    ),
                    "checkout_generation": sum(
                        sql == "select generation from archive_fence where singleton=1"
                        for _, sql, _ in statements
                    ),
                }
            ),
            flush=True,
        )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer measurement-owner"},
        ) as client:
            await client.get(BASE)
            await work(db)  # Warm the pool, readiness and worker scheduler paths.
            statements.clear()
            uploaded = await client.post(
                BASE + "/sources/upload",
                files={
                    "file": (
                        "evidence.md",
                        (
                            "# 臺灣 evidence\n\nSolar panels convert sunlight to electricity. 😀𠮷"
                        ).encode(),
                        "text/markdown",
                    )
                },
            )
            assert uploaded.status_code == 202, uploaded.text
            await work(db)
            report("upload_and_ingest")
            tid = (await client.post(BASE + "/threads", json={})).json()["id"]
            statements.clear()
            answer = await client.post(
                BASE + f"/threads/{tid}/messages",
                json={
                    "content": "What do solar panels convert?",
                    "stream": False,
                },
            )
            assert answer.status_code == 200, answer.text
            assert answer.json()["assistant_message"]["status"] == "completed"
            report("rest_answer")
            created = await client.post(
                BASE + "/notes", json={"title": "Note", "text": "Original 😀𠮷"}
            )
            assert created.status_code == 202, created.text
            await work(db)
            note = (await client.get(BASE + "/notes/" + created.json()["id"])).json()
            statements.clear()
            saved = await client.put(
                BASE + f"/sources/{note['id']}/text",
                json={
                    "text": "Edited 😀𠮷",
                    "base_version": note["base_version"],
                    "base_revision": note["revision"],
                },
            )
            assert saved.status_code == 202, saved.text
            report("note_save")
            # The mounted workspace's deduplicated queries, including shell/session.
            routes = [
                "/api/v1/session",
                BASE,
                BASE + "/models",
                BASE + "/threads?limit=200",
                BASE + f"/threads/{tid}/messages?limit=200",
                BASE + "/sources?limit=200",
                BASE + "/notes?q=&sort=updated&limit=200",
            ]
            for route in routes:
                assert (await client.get(route)).status_code == 200
            statements.clear()
            for route in routes:
                start = len(statements)
                response = await client.get(route)
                assert response.status_code == 200, response.text
                print("WORKSPACE_REQUEST", route.replace(tid, "THREAD"), len(statements) - start)
            report("workspace_open")
    finally:
        await app.state.token_usage.close()


async def test_checkout_is_free_and_first_write_is_one_trip(db: Sandbox, statements) -> None:  # noqa: F811
    await db.registry.probe(db.slug)
    statements.clear()
    async with db.connection() as conn:
        assert not statements
        await one(conn, "select title from notebook")
        assert len(statements) == 1
        statements.clear()
        await execute(conn, "update notebook set title=title")
        await execute(conn, "update notebook set title=title")
        assert len(statements) == 3  # One fence + the two actual writes.
        await conn.commit()
        statements.clear()
        await execute(conn, "update notebook set title=title")
        assert len(statements) == 2
        await conn.rollback()


async def test_new_physical_session_keeps_one_initialization_round_trip(
    db: Sandbox, statements
) -> None:  # noqa: F811
    registry = DatabaseRegistry(db.registry.settings)
    statements.clear()
    try:
        async with registry.connection(db.slug):
            assert len(statements) == 1
            assert "alter session set time_zone" in statements[0][1]
        statements.clear()
        async with registry.connection(db.slug):
            assert not statements
    finally:
        await registry.close()


async def test_read_only_cte_has_no_fence(db: Sandbox, statements) -> None:
    await db.registry.probe(db.slug)
    statements.clear()
    async with db.connection() as conn:
        result = await one(
            conn,
            "with evidence as (select title from notebook) "
            "select title, 'for update' as literal from evidence",
        )
        assert result and result["literal"] == "for update"
        assert len(statements) == 1


async def test_locking_read_enters_fence_before_row_lock(db: Sandbox, statements) -> None:
    await db.registry.probe(db.slug)
    statements.clear()
    async with db.connection() as conn:
        await one(conn, "select id from notebook for update")
        assert len(statements) == 2
        assert "lock table archive_fence" in statements[0][1]
        assert "select id from notebook for update" in statements[1][1]
        statements.clear()
        await execute(conn, "update notebook set title=title")
        assert len(statements) == 1
        await conn.rollback()
