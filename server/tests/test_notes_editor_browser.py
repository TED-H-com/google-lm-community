"""Local production-browser integration; build web first, no remote accounts or models."""

import asyncio
import json
import os
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import Sandbox, present
from test_ingest_pipeline import work

from glm.api.app import create_app
from glm.db.sql import transaction
from glm.joplin import writeback
from glm.joplin.format import parse
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import joplin

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.live
async def test_production_editor_reload_search_and_external_markdown(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = ROOT
    assert (root / "web/dist/index.html").exists(), "Run pnpm --dir web build first"
    monkeypatch.setenv("GLM_WEB_DIST", str(root / "web/dist"))
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/notebooks/test/sources",
            json={
                "kind": "text",
                "title": "Evidence 臺灣",
                "text": "甲😀𠮷乙。\nScientific evidence supports continuous urban shade.",
            },
        )
        assert response.status_code == 202
    await work(db)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    browser = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        browser = await asyncio.create_subprocess_exec(
            "node",
            "tests/notes-editor-live.mjs",
            cwd=root / "web",
            env={**os.environ, "GLM_EDITOR_BASE": f"http://127.0.0.1:{listener.getsockname()[1]}"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(browser.communicate(), 90)
        assert browser.returncode == 0, stderr.decode() + stdout.decode()
        result = json.loads(stdout)
        assert "External update 😀𠮷" in result["text"]
        assert "/n/test/passage?source=" in result["text"]
        await work(db)
        found = await search(
            db.registry,
            db.slug,
            SearchRequest(query="External update", mode="text", include_derived=False),
        )
        assert result["id"] in {hit.source.id for hit in found.hits}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            settings = (await client.post("/api/v1/notebooks/test/joplin/enable")).json()
            async with db.connection() as conn, transaction(conn):
                assert await writeback.publish(conn, result["id"])
                link = present(await joplin.source_link(conn, result["id"]))
            response = await client.get(
                f"/dav/test/{link['item_id']}.md",
                auth=httpx.BasicAuth(settings["username"], settings["password"]),
            )
            assert response.status_code == 200
            exported = parse(response.content).body
            assert "> 甲😀𠮷乙。" in exported
            assert "/n/test/passage?source=" in exported
            assert "External update 😀𠮷" in exported
    finally:
        if browser and browser.returncode is None:
            browser.kill()
            await browser.wait()
        server.should_exit = True
        await asyncio.wait_for(serving, 15)
        listener.close()
        await app.state.token_usage.close()
