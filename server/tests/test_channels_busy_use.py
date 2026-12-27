"""A busy deselected binding can refuse /use without a false outage."""

# ruff: noqa: F811
from contextlib import asynccontextmanager

import pytest
from channels_support import Platforms
from conftest import Sandbox
from test_channels import (  # noqa: F401
    _create_extra_notebooks,
    _drop_extra_users,
    channel_env,
    notebook_outage,
)

from glm.channels.service import runtime
from glm.channels.text import say
from glm.channels.types import Inbound
from glm.db.sql import Connection, one, transaction
from glm.store import channels as store
from glm.store import jobs


@pytest.mark.parametrize("silent", [False, True])
async def test_use_busy_deselected_binding_preserves_job_and_replays(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, silent: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.3
    service.settings.channel_database_timeout = 1
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
        original = await store.accept(
            conn, target, Inbound(id="busy-original", chat="123", text="ask")
        )
    async with db.registry.connection("other") as conn, transaction(conn):
        selected = await store.bind(conn, "tg", "telegram", "123", role="writer")
    await service.propagate_selection("other", selected)

    @asynccontextmanager
    async def peer():
        if silent:
            async with notebook_outage(db, "other", silent=True):
                yield
        else:
            yield

    event = Inbound(id="busy-switch", chat="123", text="/use test")
    try:
        async with peer():
            result = await service.submit("tg", event)
            replay = await service.submit("tg", event)
            assert result["state"] == "completed"
            assert result["response"]["parts"] == [say("busy", target.language)]
            assert replay["id"] == result["id"]
            assert "test" not in service._unreachable
        async with db.connection() as conn:
            assert not (await store.binding(conn, target.id)).is_selected
            job = await jobs.get(conn, original["job_id"])
            assert job and job.state == "queued"
            assert await one(conn, "select count(*) n from channel_inbox") == {"n": 2}
            assert await one(conn, "select count(*) n from channel_deliveries") == {"n": 1}
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, selected.id)).is_selected
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_use_busy_reply_cannot_write_after_binding_is_revoked(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
        await store.accept(conn, target, Inbound(id="original", chat="123", text="ask"))
    pending = store.pending

    async def revoke_after_busy_read(conn: Connection, identity: str) -> bool:
        busy = await pending(conn, identity)
        if busy:
            async with transaction(conn):
                await store.unbind(conn, identity)
        return busy

    monkeypatch.setattr(store, "pending", revoke_after_busy_read)
    event = Inbound(id="revoked-busy", chat="123", text="/use test")
    try:
        await service.submit("tg", event)
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", event) is None
            assert await one(conn, "select count(*) n from channel_deliveries") == {"n": 0}
    finally:
        await service.close()
