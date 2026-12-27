"""The API and the test sandbox both join database work before closing pools."""

import asyncio

import httpx
import pytest
from conftest import Sandbox
from test_publish import BASE, credential

from glm.api.app import create_app
from glm.db.sql import Connection
from glm.store import tokens


@pytest.mark.parametrize("lifespan", [False, True])
async def test_shutdown_joins_token_writer(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, lifespan: bool
) -> None:
    started, ended = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()

    async def held(conn: Connection, token_id: str) -> bool:
        started.set()
        try:
            await release.wait()
            return True
        finally:
            await asyncio.sleep(0)
            ended.set()

    headers = await credential(db)
    monkeypatch.setattr(tokens, "touch", held)
    db.registry.settings.shutdown_grace_seconds = 0.05
    app = create_app(registry=db.registry)
    pool = await db.registry.pool(db.slug)
    context = app.router.lifespan_context(app)
    if lifespan:
        await context.__aenter__()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(BASE + "/documents", headers=headers)
            assert response.status_code == 200
        await asyncio.wait_for(started.wait(), 5)
        task = app.state.token_usage.task
        assert task and not task.done() and pool.busy
        async with asyncio.timeout(5):
            if lifespan:
                await context.__aexit__(None, None, None)
            else:
                # ASGITransport alone never enters lifespan. raw_db closes the registry.
                await db.registry.close()
        assert ended.is_set() and task.cancelled()
        assert pool.empty and not db.registry.has_open_sessions(db.slug)
    finally:
        release.set()
        await app.state.token_usage.close()
