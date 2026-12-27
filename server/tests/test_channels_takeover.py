"""Take-over regressions: real Oracle stores, local platform peers, controlled clocks."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

# Imported pytest fixture is intentionally shadowed by test arguments.
# ruff: noqa: F811
from channels_support import Platforms
from conftest import Sandbox
from test_channels import (
    _create_extra_notebooks,
    _drop_extra_users,
    channel_env,  # noqa: F401 - shared local HTTP fixture
)

from glm.channels.service import Runtime
from glm.channels.types import Inbound
from glm.db.sql import execute, rows, transaction
from glm.jobs.context import JobContext
from glm.jobs.handlers.channels import deselect
from glm.store import channels as store
from glm.store import jobs


@pytest.fixture
async def three_notebooks(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sandbox]:
    users = await _create_extra_notebooks(db, monkeypatch, ("b", "c"))
    try:
        yield db
    finally:
        await _drop_extra_users(db, users)


async def test_selection_jobs_commit_with_each_selection_and_never_expire(
    three_notebooks: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = three_notebooks
    # Simulate death immediately after each local commit: no propagate_selection call.
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "crash")
        first = await rows(conn, "select * from jobs where kind='channel.deselect'")
        assert len(first) == 1, "selection must commit its propagation job atomically"
        await store.select(conn, target.id)
        pending = await rows(conn, "select * from jobs where kind='channel.deselect'")
        assert len(pending) == 2, "a later selection must not reuse an older timestamp"
        await execute(
            conn, "update jobs set state='cancelled' where id=:id", {"id": first[0]["id"]}
        )
        job = await jobs.claim(conn, "takeover", 60, kinds=["channel.deselect"])
    assert job is not None
    from glm.channels.service import runtime

    service = runtime(db.registry)
    service._mark_unreachable("b")
    original_connection = db.registry.connection

    @asynccontextmanager
    async def b_down(slug: str):
        if slug == "b":
            raise ConnectionError("injected notebook outage")
        async with original_connection(slug) as conn:
            yield conn

    monkeypatch.setattr(db.registry, "connection", b_down)
    last_attempt = job.model_copy(update={"attempts": job.max_attempts})
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn, "update jobs set attempts=:n where id=:id", {"n": job.max_attempts, "id": job.id}
        )
    with pytest.raises(jobs.LeaseLost):
        await deselect(JobContext(db.registry, "test", last_attempt), last_attempt.payload)
    monkeypatch.setattr(db.registry, "connection", original_connection)
    async with db.connection() as conn:
        saved = await jobs.get(conn, job.id)
    assert saved is not None and saved.state == "queued"
    assert saved.attempts == job.max_attempts - 1


async def test_routing_three_databases_restart_switch_ties_and_scan_bound(
    three_notebooks: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = three_notebooks
    clock = [0.0]
    first = Runtime(db.registry, clock=lambda: clock[0])
    second = Runtime(db.registry, clock=lambda: clock[0])
    original_connection = db.registry.connection
    unavailable: set[str] = set()
    connections = 0

    @asynccontextmanager
    async def connection(slug: str):
        nonlocal connections
        connections += 1
        if slug in unavailable:
            raise ConnectionError("test notebook unavailable")
        async with original_connection(slug) as conn:
            yield conn

    monkeypatch.setattr(db.registry, "connection", connection)
    try:
        for slug in ("test", "b", "c"):
            async with db.registry.connection(slug) as conn, transaction(conn):
                target = await store.bind(conn, "tg", "telegram", "routing")
            await first.propagate_selection(slug, target)
        # A fresh process, clock zero, and an unselected unavailable notebook.
        unavailable.add("b")
        declined = await second.receive("tg", Inbound(id="fresh", chat="routing", text="/help"))
        assert declined["state"] == "unavailable"
        fresh_body = json.dumps(declined["response"])
        assert "was not accepted" in fresh_body and "/use" not in fresh_body
        unavailable.clear()
        result = await second.receive("tg", Inbound(id="fresh", chat="routing", text="/help"))
        assert result["notebook"] == "c"
        async with original_connection("c") as conn, transaction(conn):
            await store.save_response(conn, result["id"], {"parts": ["ok"]}, completed=True)
        # Selected notebook goes away. Every message stays unacknowledged, scans are bounded.
        unavailable.clear()
        unavailable.add("c")
        second._unreachable.clear()
        for index in range(3):
            before = connections
            incoming = Inbound(id=f"down-{index}", chat="routing", text="hello")
            declined = await second.receive("tg", incoming)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use test" in body and "/use b" in body
            async with original_connection("test") as conn:
                assert await store.receipt(conn, "tg", incoming) is None
            async with original_connection("b") as conn:
                assert await store.receipt(conn, "tg", incoming) is None
            if index:
                # Receipt checks retry peers before using the cached routing result.
                assert 0 < connections - before <= 3
        # Switch from another process is visible at its next message, no TTL extension.
        unavailable.clear()
        first._unreachable.clear()
        second._unreachable.clear()
        async with original_connection("b") as conn, transaction(conn):
            target_b = (await store.bindings(conn, "tg", "routing"))[0]
            target_b = await store.select(conn, target_b.id)
        await first.propagate_selection("b", target_b)
        clock[0] = 11.0
        out = await second.receive("tg", Inbound(id="switch", chat="routing", text="/help"))
        assert out["notebook"] == "b"
        route_time = second._routes[("tg", "routing")][0]
        clock[0] = 20.0
        out = await second.receive("tg", Inbound(id="warm", chat="routing", text="/help"))
        assert out["notebook"] == "b"
        assert second._routes[("tg", "routing")][0] == route_time
        # Two exact-time selections, no deselect has arrived: same winner in both processes.
        targets = {}
        for slug in ("test", "b", "c"):
            async with original_connection(slug) as conn, transaction(conn):
                await execute(
                    conn,
                    "update channel_bindings set selected_at=to_timestamp_tz("
                    "'2026-01-01 00:00:00 +00:00','YYYY-MM-DD HH24:MI:SS TZH:TZM'),"
                    "deselected_at=null",
                )
                targets[slug] = (await store.bindings(conn, "tg", "routing"))[0]
        winner = max(targets, key=lambda s: targets[s].id)
        for service in (first, second):
            service._evict_chat_cache("tg", "routing")
        out = await second.receive("tg", Inbound(id="tie", chat="routing", text="/help"))
        assert out["notebook"] == winner
        # Delayed competing deselects cannot erase the winning equal-time selection.
        for slug, target in targets.items():
            await first.propagate_selection(slug, target)
        selected = []
        for slug in targets:
            async with original_connection(slug) as conn:
                selected += [
                    slug for b in await store.bindings(conn, "tg", "routing") if b.is_selected
                ]
        assert selected == [winner]
        # Reporting the same DB username is irrelevant; open pools retain real connections.
        entries = await db.registry.entries()
        for config in entries.values():
            config.user = "GLMAPP"
        fresh = Runtime(db.registry, clock=lambda: clock[0])
        try:
            out = await fresh.receive("tg", Inbound(id="same-user", chat="routing", text="/help"))
            assert out["notebook"] == winner
            before = connections
            await fresh.receive("tg", Inbound(id="stranger", chat="nobody", text="hello"))
            assert connections > before
            before = connections
            await fresh.receive("tg", Inbound(id="stranger2", chat="nobody", text="hello"))
            assert connections - before == 3  # One receipt lookup per reachable notebook.
        finally:
            await fresh.close()
    finally:
        await first.close()
        await second.close()


async def test_replayed_stop_and_new_do_not_mutate_again(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "replay")
        await service.propagate_selection("test", target)
        first = await service.receive("tg", Inbound(id="q1", chat="replay", text="one"))
        second = await service.receive("tg", Inbound(id="q2", chat="replay", text="two"))
        stop = Inbound(id="stop", chat="replay", text="/stop")
        await service.receive("tg", stop)
        await service.receive("tg", stop)
        async with db.connection() as conn:
            assert (await store.inbox(conn, first["id"]))["state"] == "completed"
            assert (await store.inbox(conn, second["id"]))["state"] == "queued", (
                "replayed stop cancelled the next question"
            )
        new = Inbound(id="new", chat="replay", text="/new")
        await service.receive("tg", new)
        async with db.connection() as conn:
            before = (await store.binding(conn, target.id)).thread_id
        await service.receive("tg", new)
        async with db.connection() as conn:
            assert (await store.binding(conn, target.id)).thread_id == before
    finally:
        await service.close()
