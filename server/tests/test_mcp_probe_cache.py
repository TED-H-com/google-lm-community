"""Controlled-clock recovery and actual pooled readiness probes."""

import asyncio
from types import SimpleNamespace

from conftest import Sandbox, present
from test_mcp_units import Clock

from glm.cloud.models import CloudConnection
from glm.mcp import auth


async def test_silent_notebook_recovers_after_cache_expiry(db: Sandbox, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setenv("GLM_MCP_UNREACHABLE_SECONDS", "15")
    real_probe = db.registry.probe
    calls = 0

    async def once_silent(slug):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.Event().wait()
        return await real_probe(slug)

    monkeypatch.setattr(db.registry, "probe", once_silent)
    assert (
        present((await auth.check(db.registry, db.slug, db.config, 0.02, None))[0]).state
        == "unreachable"
    )
    clock.now = 14.9
    assert (
        present((await auth.check(db.registry, db.slug, db.config, 3, None))[0]).state
        == "unreachable"
    )
    assert calls == 1
    clock.now = 15.1
    assert present((await auth.check(db.registry, db.slug, db.config, 3, None))[0]).state == "ready"
    assert calls == 2 and (await db.registry.pool(db.slug)).busy == 0


async def test_changed_configuration_invalidates_negative_memory(db: Sandbox, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=clock))
    real_probe = db.registry.probe

    async def silent(slug):
        await asyncio.Event().wait()

    monkeypatch.setattr(db.registry, "probe", silent)
    assert (
        present((await auth.check(db.registry, db.slug, db.config, 0.02, None))[0]).state
        == "unreachable"
    )
    monkeypatch.setattr(db.registry, "probe", real_probe)
    config = db.config.model_copy(update={"quota_gb": 19})
    assert present((await auth.check(db.registry, db.slug, config, 3, None))[0]).state == "ready"


async def test_parallel_probes_respect_the_notebook_pool(db: Sandbox):
    await db.registry.close()
    db.registry.settings.pool_max = 1
    values = await asyncio.gather(
        *(auth.check(db.registry, db.slug, db.config, 5, None) for _ in range(20))
    )
    assert all(info is not None and info.state == "ready" for info, _ in values)
    pool = await db.registry.pool(db.slug)
    assert pool.busy == 0 and pool.opened == 1


async def test_stopped_cloud_is_reported_while_database_does_not_answer(db: Sandbox, monkeypatch):
    config = db.config.model_copy(
        update={
            "cloud": CloudConnection(
                profile="test",
                region="test",
                database_id="test",
                compartment_id="test",
            )
        }
    )
    finished = asyncio.Event()

    async def blocked(slug, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async def stopped(slug, config):
        return "STOPPED", "Stopped for this test"

    monkeypatch.setattr(db.registry, "probe", blocked)
    monkeypatch.setattr("glm.cloud.monitor.hint", stopped)
    info, _ = await auth.check(db.registry, db.slug, config, 0.2, None)
    notice = auth.explain(db.slug, present(info), config)
    assert notice.state == "stopped" and "glm cloud start test" in notice.reason
    assert finished.is_set()
