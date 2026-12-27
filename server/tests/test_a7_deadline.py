"""A list or storage request has one deadline, including registry lookup and cleanup."""

import asyncio
import time

import httpx
import pytest
from conftest import Sandbox

from glm.api.app import create_app
from glm.db import registry as registry_module
from glm.dto import DatabaseInfo


@pytest.mark.parametrize("surface", ["list", "duplicates", "storage"])
async def test_result_during_cleanup_is_still_a_timeout(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    monkeypatch.setattr(registry_module, "LIST_DEADLINE_SECONDS", 0.15)
    original = db.registry.probe
    await original("test", force=True)

    async def slow_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            return await original(slug, force=force, include_counts=include_counts)
        raise AssertionError("the deadline did not cancel the probe")

    monkeypatch.setattr(db.registry, "probe", slow_probe)
    if surface == "storage":
        db.registry.settings.auth_disabled = True
        app = create_app(registry=db.registry)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/notebook-storage")
        assert response.status_code == 200
        assert response.json()["test"] is None
    else:
        results = await (db.registry.list() if surface == "list" else db.registry.duplicates())
        item = next(item for item in results if item.slug == "test")
        assert item.state == "unreachable" and item.error == "timeout"


@pytest.mark.parametrize("surface", ["list", "duplicates", "storage"])
@pytest.mark.parametrize("returns_during_cleanup", [False, True])
async def test_registry_lookup_shares_request_deadline(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, surface: str, returns_during_cleanup: bool
) -> None:
    monkeypatch.setattr(registry_module, "LIST_DEADLINE_SECONDS", 0.05)
    original = db.registry.entries

    async def slow_entries():
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            if not returns_during_cleanup:
                raise
        return await original()

    monkeypatch.setattr(db.registry, "entries", slow_entries)
    if surface == "storage":
        db.registry.settings.auth_disabled = True
        app = create_app(registry=db.registry)
        started = time.monotonic()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/notebook-storage")
        assert response.status_code == 200
        assert response.json() == {}
    else:
        started = time.monotonic()
        results = await (db.registry.list() if surface == "list" else db.registry.duplicates())
        assert results == []
    assert time.monotonic() - started < 0.75


async def test_storage_ignores_capacity_result_arriving_during_cleanup(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry_module, "LIST_DEADLINE_SECONDS", 0.05)

    async def slow_probe(slug: str, **kwargs: object) -> DatabaseInfo:
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            return DatabaseInfo(slug=slug, state="unreachable", error="ORA-00018")
        raise AssertionError("the deadline did not cancel the probe")

    monkeypatch.setattr(db.registry, "probe", slow_probe)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/notebook-storage")
    assert response.status_code == 200
    assert response.json()["test"] is None
