"""Receipt replay boundaries through authenticated channel ingress and real Oracle."""

# ruff: noqa: F811
import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import _create_extra_notebooks, _drop_extra_users, channel_env  # noqa: F401

from glm.api.app import create_app
from glm.channels.adapters.telegram import Telegram
from glm.channels.runner import poll
from glm.channels.service import Runtime, runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db import migrations
from glm.db.sql import Connection, execute, one, transaction
from glm.dto import DatabaseInfo
from glm.store import channels as store


def line_event(identity: str, text: str, timestamp: float) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(
        {
            "events": [
                {
                    "type": "message",
                    "timestamp": int(timestamp * 1000),
                    "source": {"type": "user", "userId": "123"},
                    "message": {"type": "text", "id": identity, "text": text},
                }
            ]
        }
    ).encode()
    signature = base64.b64encode(
        hmac.new(b"test-secret-value-12345", body, hashlib.sha256).digest()
    ).decode()
    return body, {"X-Line-Signature": signature}


async def test_line_old_signed_event_is_acknowledged_without_execution(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "line", "line", "123", role="writer")
    body, headers = line_event("old", "/new", time.time() - 3601)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            response = await client.post("/channels/line/line", content=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["items"][0]["state"] == "ignored"
        async with db.connection() as conn:
            assert (await store.binding(conn, target.id)).thread_id is None
            assert await store.receipt(conn, "line", Inbound(id="old", chat="123")) is None
    finally:
        await service.close()


@pytest.mark.parametrize("recent_outage", [False, True])
async def test_line_redelivery_after_switch_reuses_original_receipt(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, recent_outage: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            other = await store.bind(conn, "line", "line", "123", role="writer")
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "line", "line", "123", role="writer")
        await service.propagate_selection("test", target)
        first_body, first_headers = line_event("first", "/new", time.time() - 60)
        switch_body, switch_headers = line_event("switch", "/use other", time.time())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            first = await client.post(
                "/channels/line/line", content=first_body, headers=first_headers
            )
            assert first.status_code == 200
            switch = await client.post(
                "/channels/line/line", content=switch_body, headers=switch_headers
            )
            assert switch.status_code == 200
            if recent_outage:
                # The database has recovered, but its ten-second outage mark remains.
                service._mark_unreachable("test")
            replay = await client.post(
                "/channels/line/line", content=first_body, headers=first_headers
            )
            assert replay.status_code == 200
        assert replay.json()["items"][0]["id"] == first.json()["items"][0]["id"]
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, other.id)).thread_id is None
            assert await store.receipt(conn, "line", Inbound(id="first", chat="123")) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_other_channels_reuse_receipts_after_switch(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        for account, channel in (("tg", "telegram"), ("hook", "webhook"), ("discord", "discord")):
            async with db.registry.connection("other") as conn, transaction(conn):
                await store.bind(conn, account, channel, "123", role="writer")
            async with db.connection() as conn, transaction(conn):
                target = await store.bind(conn, account, channel, "123", role="writer")
            await service.propagate_selection("test", target)
            event = Inbound(id="first", chat="123", text="/new")
            first = await service.submit(account, event)
            await service.submit(account, Inbound(id="switch", chat="123", text="/use other"))
            replay = await service.submit(account, event)
            assert replay["id"] == first["id"]
            async with db.registry.connection("other") as conn:
                assert await store.receipt(conn, account, event) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_use_redelivery_checks_peer_with_stale_binding_cache(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.clock = lambda: 0.0
    event = Inbound(id="switch", chat="123", text="/use other", timestamp=time.time())
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "line", "line", "123", role="writer")
        await service.locate("line", event)  # Cache that the peer has no binding.
        async with db.registry.connection("other") as conn, transaction(conn):
            target = await store.bind(conn, "line", "line", "123", role="writer")
            original = await store.accept(conn, target, event, {"parts": ["switched"]})
        replay = await service.submit("line", event)
        assert replay["id"] == original["id"]
        async with db.connection() as conn:
            assert await store.receipt(conn, "line", event) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("times_out", [False, True])
async def test_redelivery_waits_for_slow_receipt_lookup(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, times_out: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            other = await store.bind(conn, "line", "line", "123", role="writer")
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "line", "line", "123", role="writer")
        await service.propagate_selection("test", target)
        event = Inbound(id="slow-replay", chat="123", text="/new", timestamp=time.time())
        first = await service.receive("line", event)
        await service.receive("line", Inbound(id="switch-slow", chat="123", text="/use other"))
        service.settings.channel_lookup_timeout = 0.1
        service.settings.channel_database_timeout = 4
        original = store.bound_receipt
        found = asyncio.Event()
        release = asyncio.Event()

        async def slow_receipt(
            conn: Connection, account: str, incoming: Inbound
        ) -> dict[str, Any] | None:
            receipt = await original(conn, account, incoming)
            if receipt:
                found.set()
                await release.wait()
            return receipt

        monkeypatch.setattr(store, "bound_receipt", slow_receipt)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            started = time.monotonic()
            lookup = group.create_task(service.receive("line", event))
            await asyncio.wait_for(found.wait(), 5)
            if not times_out:
                # Hold the actual receipt past the short wait, then let it win.
                await asyncio.sleep(service.settings.channel_lookup_timeout)
                assert not lookup.done()
                release.set()
        replay = lookup.result()
        if times_out:
            assert time.monotonic() - started >= service.settings.channel_database_timeout
            declined = replay
            assert declined["state"] == "unavailable"
            assert "was not accepted" in json.dumps(declined["response"])
            assert "/use" not in json.dumps(declined["response"])
            async with db.registry.connection("other") as conn:
                assert await store.receipt(conn, "line", event) is None
            monkeypatch.setattr(store, "bound_receipt", original)
            replay = await service.receive("line", event)
        assert replay["id"] == first["id"]
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, other.id)).thread_id is None
            assert await store.receipt(conn, "line", event) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_redelivery_finds_receipt_after_unbind_and_bind_elsewhere(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "line", "line", "123", role="writer")
        await service.propagate_selection("test", target)
        event = Inbound(id="revoked-replay", chat="123", text="/new", timestamp=time.time())
        first = await service.receive("line", event)
        async with db.connection() as conn, transaction(conn):
            await store.unbind(conn, target.id)
        async with db.registry.connection("other") as conn, transaction(conn):
            other = await store.bind(conn, "line", "line", "123", role="writer")
        await service.propagate_selection("other", other)
        replay = await service.receive("line", event)
        assert replay["id"] == first["id"]
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, other.id)).thread_id is None
            assert await store.receipt(conn, "line", event) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_lookup_repairs_competing_selections_before_peer_outage(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    connection = db.registry.connection
    other_down = False

    @asynccontextmanager
    async def controlled(slug):
        if slug == "other":
            if other_down:
                raise ConnectionError("injected notebook outage")
            await asyncio.sleep(0.35)
        async with connection(slug) as conn:
            yield conn

    try:
        async with connection("test") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '26' hour "
                "where id=:id",
                {"id": old.id},
            )
            old = await store.binding(conn, old.id)
        async with connection("other") as conn, transaction(conn):
            new = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": new.id},
            )
        service._cache_route("tg", "123", "test", old)
        monkeypatch.setattr(db.registry, "connection", controlled)

        event = Inbound(id="repeat-after-switch", chat="123", text="/new")
        first = await service.receive("tg", event)
        assert first["notebook"] == "other"
        async with connection("test") as conn:
            assert not (await store.binding(conn, old.id)).is_selected

        other_down = True
        service._unreachable.clear()
        for incoming in (event, Inbound(id="new-after-switch", chat="123", text="/new")):
            declined = await service.receive("tg", incoming)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use test" in body
            async with connection("test") as conn:
                assert await store.receipt(conn, "tg", incoming) is None
    finally:
        monkeypatch.setattr(db.registry, "connection", connection)
        await service.close()
        await _drop_extra_users(db, users)


async def test_healthy_slow_peer_wins_over_older_selection_and_reuses_receipt(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    connection = db.registry.connection

    @asynccontextmanager
    async def controlled(slug):
        if slug == "other":
            await asyncio.sleep(0.35)
        async with connection(slug) as conn:
            yield conn

    try:
        async with connection("test") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '26' hour "
                "where id=:id",
                {"id": old.id},
            )
        async with connection("other") as conn, transaction(conn):
            new = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '1' hour "
                "where id=:id",
                {"id": new.id},
            )
        monkeypatch.setattr(db.registry, "connection", controlled)

        event = Inbound(id="slow-healthy-peer", chat="123", text="/new")
        first = await service.receive("tg", event)
        assert first["notebook"] == "other"
        async with connection("test") as conn:
            assert not (await store.binding(conn, old.id)).is_selected
            assert (await store.binding(conn, old.id)).thread_id is None
            assert await store.receipt(conn, "tg", event) is None

        async with connection("test") as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '26' hour, "
                "deselected_at=null where id=:id",
                {"id": old.id},
            )
        service._routes.clear()
        replay = await service.receive("tg", event)
        assert replay["notebook"] == "other"
        assert replay["id"] == first["id"]
        async with connection("test") as conn:
            assert (await store.binding(conn, old.id)).thread_id is None
            assert await store.receipt(conn, "tg", event) is None
    finally:
        monkeypatch.setattr(db.registry, "connection", connection)
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.oracle_exclusive
async def test_silent_peer_waits_for_lookup_timeout_before_shortcut(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "established", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": target.id},
            )
        before, other = db.path.read_text().split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)

        service.settings.channel_lookup_timeout = 0.6
        service.settings.channel_database_timeout = 5.0
        event = Inbound(id="wait-full-lookup-timeout", chat="established", text="/new")
        started = time.monotonic()
        task = asyncio.create_task(service.receive("tg", event))
        await asyncio.sleep(0.35)
        assert not task.done(), "shortcut ran before channel_lookup_timeout elapsed"
        result = await asyncio.wait_for(task, timeout=2.0)
        elapsed = time.monotonic() - started
        assert elapsed >= service.settings.channel_lookup_timeout
        assert result["notebook"] == "test"
    finally:
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)


async def test_locate_repairs_equal_time_selections(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    try:
        bindings = {}
        for slug in ("test", "other"):
            async with db.registry.connection(slug) as conn, transaction(conn):
                target = await store.bind(conn, "tg", "telegram", "123", role="writer")
                await execute(
                    conn,
                    "update channel_bindings set selected_at=to_timestamp_tz("
                    "'2026-01-01 00:00:00 +00:00','YYYY-MM-DD HH24:MI:SS TZH:TZM') "
                    "where id=:id",
                    {"id": target.id},
                )
                bindings[slug] = await store.binding(conn, target.id)
        winner = max(bindings, key=lambda slug: bindings[slug].id)
        await service.locate("tg", Inbound(id="locate", chat="123"))
        for slug, target in bindings.items():
            async with db.registry.connection(slug) as conn:
                assert (await store.binding(conn, target.id)).is_selected == (slug == winner)
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_replay_after_unpropagated_new_selection_is_held_on_next_lookup(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    service._selection_retry_interval = 300
    connection = db.registry.connection
    propagate = service.propagate_selection
    old_down = False
    new_down = False

    @asynccontextmanager
    async def controlled(slug):
        if (slug == "test" and old_down) or (slug == "other" and new_down):
            raise ConnectionError("injected notebook outage")
        if slug == "test" and not new_down:
            await asyncio.sleep(0.1)
        async with connection(slug) as conn:
            yield conn

    async def propagation_with_outage(slug, target):
        nonlocal old_down
        old_down = True
        await propagate(slug, target)

    try:
        async with connection("test") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": old.id},
            )
        async with connection("other") as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "123", role="writer")
        monkeypatch.setattr(db.registry, "connection", controlled)
        monkeypatch.setattr(service, "propagate_selection", propagation_with_outage)
        event = Inbound(id="repeat", chat="123", text="/new")
        first = await service.receive("tg", event)
        assert first["notebook"] == "other"
        async with connection("test") as conn:
            assert (await store.binding(conn, old.id)).is_selected

        old_down, new_down = False, True
        for incoming in (event, Inbound(id="fresh", chat="123", text="/new")):
            declined = await service.receive("tg", incoming)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use test" in body
            async with connection("test") as conn:
                assert await store.receipt(conn, "tg", incoming) is None
                assert not (await store.binding(conn, old.id)).is_selected
    finally:
        monkeypatch.setattr(db.registry, "connection", connection)
        await service.close()
        await _drop_extra_users(db, users)


async def test_failed_deselection_is_retried_without_an_incoming_message(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    connection = db.registry.connection
    old_down = True
    new_down = False
    monkeypatch.setattr(service, "_selection_retry_interval", 0.05, raising=False)

    @asynccontextmanager
    async def controlled(slug):
        if (slug == "test" and old_down) or (slug == "other" and new_down):
            raise ConnectionError("injected notebook outage")
        async with connection(slug) as conn:
            yield conn

    try:
        async with connection("test") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": old.id},
            )
        async with connection("other") as conn, transaction(conn):
            new = await store.bind(conn, "tg", "telegram", "123", role="writer")
            event = Inbound(id="accepted-before-outage", chat="123", text="/new")
            await store.accept(conn, new, event)
        monkeypatch.setattr(db.registry, "connection", controlled)
        await service.propagate_selection("other", new)
        async with connection("test") as conn:
            assert (await store.binding(conn, old.id)).is_selected

        old_down = False
        selected = True
        for _ in range(40):
            async with connection("test") as conn:
                selected = (await store.binding(conn, old.id)).is_selected
            if not selected:
                break
            await asyncio.sleep(0.05)
        assert not selected, "recovered notebook retained the stale selection"
        new_down = True
        for incoming in (event, Inbound(id="new-after-recovery", chat="123", text="/new")):
            declined = await service.receive("tg", incoming)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use test" in body
            async with connection("test") as conn:
                assert await store.receipt(conn, "tg", incoming) is None
    finally:
        monkeypatch.setattr(db.registry, "connection", connection)
        await service.close()
        await _drop_extra_users(db, users)


async def test_deselection_retry_keeps_progress_when_a_later_update_fails(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    deselect = store.deselect
    try:
        async with db.connection() as conn, transaction(conn):
            old_first = await store.bind(conn, "tg", "telegram", "first", role="writer")
            old_second = await store.bind(conn, "tg", "telegram", "second", role="writer")
        async with db.registry.connection("other") as conn, transaction(conn):
            first = await store.bind(conn, "tg", "telegram", "first", role="writer")
            second = await store.bind(conn, "tg", "telegram", "second", role="writer")
        for target in (first, second):
            service._remember_deselection(
                "test", "tg", target.chat_id, target.selected_at, target.id
            )

        async def fail_second(conn, account, chat_id, **kwargs):
            if chat_id == "second":
                raise ConnectionError("injected deselection failure")
            await deselect(conn, account, chat_id, **kwargs)

        monkeypatch.setattr(store, "deselect", fail_second)
        async with db.connection() as conn:
            with pytest.raises(ConnectionError):
                await service._apply_pending_deselections("test", conn)
        async with db.connection() as conn:
            assert not (await store.binding(conn, old_first.id)).is_selected
            assert (await store.binding(conn, old_second.id)).is_selected
        assert ("test", "tg", "first") not in service._pending_deselections
        assert ("test", "tg", "second") in service._pending_deselections
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_unrelated_pending_deselection_does_not_block_receipt_lookup(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "current", role="writer")
            unrelated = await store.bind(conn, "tg", "telegram", "unrelated", role="writer")
        service._remember_deselection(
            "test", "tg", "unrelated", unrelated.selected_at, unrelated.id
        )

        async def fail_unrelated(conn, account, chat_id, **kwargs):
            raise ConnectionError("injected unrelated deselection failure")

        monkeypatch.setattr(store, "deselect", fail_unrelated)
        result = await service.receive("tg", Inbound(id="current-event", chat="current"))
        assert result["notebook"] == "test"
        assert ("test", "tg", "unrelated") in service._pending_deselections
    finally:
        await service.close()


@pytest.mark.oracle_exclusive
@pytest.mark.parametrize("outage", ["refused", "silent"])
async def test_established_binding_proceeds_during_peer_outage(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    if outage == "refused":
        server.close()
        await server.wait_closed()
    try:
        bindings = {}
        async with db.connection() as conn, transaction(conn):
            for chat, hours in (("established", 25), ("recent", 1)):
                target = await store.bind(conn, "tg", "telegram", chat, role="writer")
                bindings[chat] = target.id
                await execute(
                    conn,
                    "update channel_bindings set selected_at=systimestamp-"
                    "numtodsinterval(:hours,'HOUR') where id=:id",
                    {"hours": hours, "id": target.id},
                )
        async with db.registry.connection("other") as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "offline", role="writer")

        before, other = db.path.read_text().split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)

        service.settings.channel_database_timeout = 4
        for chat in ("recent", "offline"):
            event = Inbound(id=f"held-{chat}", chat=chat, text="hello")
            started = time.monotonic()
            declined = await service.receive("tg", event)
            if outage == "silent":
                assert peers
                assert time.monotonic() - started >= service.settings.channel_database_timeout
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use" not in body
            async with db.connection() as conn:
                assert await store.receipt(conn, "tg", event) is None

        # A silent peer must not consume the whole database budget for an old binding.
        service.settings.channel_database_timeout = 10
        service._mark_unreachable("test")  # The successful scan supersedes this stale mark.
        event = Inbound(id="accepted", chat="established", text="hello")
        result = await asyncio.wait_for(service.receive("tg", event), timeout=3)
        assert result["notebook"] == "test"
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", event)
            assert receipt is not None and receipt["id"] == result["id"]

        # A selection made after the scan invalidates the shortcut before any write.
        for text in ("another message", "/new"):
            async with db.connection() as conn, transaction(conn):
                await execute(
                    conn,
                    "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                    "where id=:id",
                    {"id": bindings["established"]},
                )
            original_lock = store.lock_binding
            reselected = False

            async def change_selection(conn, identity, _original_lock=original_lock, **kwargs):
                nonlocal reselected
                if identity == bindings["established"] and not reselected:
                    reselected = True
                    async with db.connection() as other_conn, transaction(other_conn):
                        await store.select(other_conn, identity)
                return await _original_lock(conn, identity, **kwargs)

            event = Inbound(id=f"changed-{text}", chat="established", text=text)
            with monkeypatch.context() as patch:
                patch.setattr(store, "lock_binding", change_selection)
                with pytest.raises(NotebookUnavailableError):
                    await service.receive("tg", event)
            assert reselected
            async with db.connection() as conn:
                assert await store.receipt(conn, "tg", event) is None
    finally:
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)


async def test_receipt_retention_covers_at_least_one_day(
    db: Sandbox, channel_env: Platforms
) -> None:
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "line", "line", "123", role="writer")
        event = Inbound(id="retained", chat="123", text="/new")
        await store.accept(conn, target, event, {"parts": ["ok"]})
        await execute(
            conn,
            "update channel_inbox set created_at=systimestamp-interval '23' hour "
            "where event_id=:event",
            {"event": event.id},
        )
        await store.prune(conn, retention_days=1)
        assert await store.receipt(conn, "line", event) is not None
        await execute(
            conn,
            "update channel_inbox set created_at=systimestamp-interval '25' hour "
            "where event_id=:event",
            {"event": event.id},
        )
        await store.prune(conn, retention_days=1)
        assert await store.receipt(conn, "line", event) is None


async def test_stale_readiness_cache_and_unreachable_mark_do_not_skip_deselection(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    service._selection_retry_interval = 300
    connection = db.registry.connection
    old_down = True

    @asynccontextmanager
    async def controlled(slug):
        if slug == "test" and old_down:
            raise ConnectionError("injected notebook outage")
        async with connection(slug) as conn:
            yield conn

    try:
        async with connection("test") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '26' hour "
                "where id=:id",
                {"id": old.id},
            )
        async with connection("other") as conn, transaction(conn):
            new = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '1' hour "
                "where id=:id",
                {"id": new.id},
            )
        monkeypatch.setattr(db.registry, "connection", controlled)
        assert (await db.registry.probe("test")).state != "ready"
        service._mark_unreachable("test")

        old_down = False
        result = await service.receive(
            "tg", Inbound(id="reconcile-inside-cache-window", chat="123", text="/new")
        )
        assert result["notebook"] == "other"
        async with connection("test") as conn:
            assert not (await store.binding(conn, old.id)).is_selected
        assert ("test", "tg", "123") not in service._pending_deselections
        assert "test" not in service._unreachable
    finally:
        monkeypatch.setattr(db.registry, "connection", connection)
        await service.close()
        await _drop_extra_users(db, users)


async def test_external_bind_overrides_cached_unavailable_chat(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await store.deselect(
                conn, "tg", "123", before_or_at=target.selected_at, winner_id=target.id + "z"
            )
        first = await service.receive("tg", Inbound(id="fill-unavailable", chat="123", text="hi"))
        assert first["state"] == "unavailable"
        assert ("tg", "123") in service._unavailable_chats

        async with db.connection() as conn, transaction(conn):
            await store.select(conn, target.id)
        second = await service.receive(
            "tg", Inbound(id="after-external-bind", chat="123", text="hi")
        )
        assert second["state"] == "queued"
        assert second["notebook"] == "test"
        assert ("tg", "123") not in service._unavailable_chats
    finally:
        await service.close()


async def test_external_switch_overrides_cached_bindings_after_invalid_pair(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "123", role="writer")
        invalid = await service.receive(
            "tg", Inbound(id="invalid-pair", chat="123", text="/pair GLM-INVALID-CODE")
        )
        assert invalid["state"] == "unpaired"
        service._routes.pop(("tg", "123"), None)
        assert ("test", "tg", "123") in service._bindings

        async with db.registry.connection("other") as conn, transaction(conn):
            new = await store.bind(conn, "tg", "telegram", "123", role="writer")
        async with db.connection() as conn, transaction(conn):
            await store.deselect(conn, "tg", "123", before_or_at=new.selected_at, winner_id=new.id)

        switched = await service.receive(
            "tg", Inbound(id="after-external-switch", chat="123", text="hi")
        )
        assert switched["state"] == "queued"
        assert switched["notebook"] == "other"
        assert ("test", "tg", "123") not in service._bindings
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.oracle_exclusive
@pytest.mark.parametrize("outage", ["refused", "silent"])
async def test_event_later_than_selection_takes_the_receipt_shortcut(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    """A one-hour selection still routes an event more than 10 seconds after it.

    The outage is the one `test_established_binding_proceeds_during_peer_outage` uses:
    `registry.connection` meets a closed port or a peer that accepts and sends nothing.
    """
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    if outage == "refused":
        server.close()
        await server.wait_closed()
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "young", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '1' hour "
                "where id=:id",
                {"id": target.id},
            )
            target = await store.binding(conn, target.id)
        selected = target.selected_at.timestamp()
        async with db.registry.connection("other") as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "offline", role="writer")

        before, other = db.path.read_text().split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)
        service.settings.channel_lookup_timeout = 0.5
        service.settings.channel_database_timeout = 2.0

        async def accepted(event: Inbound, *, waits: bool) -> None:
            if waits:
                started = time.monotonic()
                task = asyncio.create_task(service.receive("tg", event))
                await asyncio.sleep(0.25)
                assert not task.done(), "shortcut ran before channel_lookup_timeout"
                result = await asyncio.wait_for(task, timeout=4)
                assert time.monotonic() - started >= service.settings.channel_lookup_timeout
            else:
                result = await service.receive("tg", event)
            assert result["notebook"] == "test"
            async with db.connection() as conn:
                receipt = await store.receipt(conn, "tg", event)
                assert receipt is not None and receipt["id"] == result["id"]

        async def held(event: Inbound) -> None:
            started = time.monotonic()
            result = await service.receive("tg", event)
            if outage == "silent":
                assert time.monotonic() - started >= service.settings.channel_database_timeout
            body = json.dumps(result["response"])
            assert result["state"] == "unavailable"
            assert "was not accepted" in body
            assert "/use" not in body
            async with db.connection() as conn:
                assert await store.receipt(conn, "tg", event) is None
            assert "other" in service._unreachable

        waits = outage == "silent"
        await accepted(
            Inbound(id=f"{outage}-later", chat="young", text="hello", timestamp=selected + 11),
            waits=waits,
        )
        await held(
            Inbound(id=f"{outage}-inside", chat="young", text="hello", timestamp=selected + 9)
        )
        await held(Inbound(id=f"{outage}-undated", chat="young", text="hello"))

        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": target.id},
            )
        await accepted(
            Inbound(id=f"{outage}-old", chat="young", text="hello"),
            waits=waits,
        )
    finally:
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.oracle_exclusive
async def test_silent_peer_declines_unplaceable_updates_and_confirms_settled(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A silent peer declines an unbound chat and a young selection, then confirms an old one.

    The outage is the silent peer from `test_established_binding_proceeds_during_peer_outage`.
    """
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []
    connected = asyncio.Event()

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)
        connected.set()

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    stop = asyncio.Event()
    runner: asyncio.Task[None] | None = None
    try:
        async with db.connection() as conn, transaction(conn):
            young = await store.bind(conn, "tg", "telegram", "88002", role="writer", language="en")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '1' hour "
                "where id=:id",
                {"id": young.id},
            )
            settled = await store.bind(
                conn, "tg", "telegram", "88003", role="writer", language="en"
            )
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": settled.id},
            )
            line_young = await store.bind(conn, "line", "line", "line-young", role="writer")
            line_young = await store.binding(conn, line_young.id)
        before, other = db.path.read_text().split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)
        service.settings.channel_lookup_timeout = 0.3
        service.settings.channel_database_timeout = 5
        service.settings.channel_poll_backoff = 0.01

        started = time.monotonic()
        declined = await service.receive(
            "tg", Inbound(id="nowhere-direct", chat="88000", text="hello")
        )
        assert time.monotonic() - started >= service.settings.channel_database_timeout
        assert declined["state"] == "unavailable"
        assert "was not accepted" in json.dumps(declined["response"])
        assert "/use" not in json.dumps(declined["response"])
        async with db.connection() as conn:
            direct = Inbound(id="nowhere-direct", chat="88000")
            assert await store.receipt(conn, "tg", direct) is None
        assert "other" in service._unreachable

        channel_env.updates.extend(
            [
                telegram("nowhere", 401, 88000),
                telegram("young", 402, 88002),
                telegram("settled", 403, 88003),
            ]
        )
        adapter = service.adapter("tg")
        assert isinstance(adapter, Telegram)
        runner = asyncio.create_task(poll(service, "tg", adapter, stop))
        async with asyncio.timeout(30):
            while not any(  # noqa: ASYNC110
                path.endswith("getUpdates") and body.get("offset", 0) >= 404
                for path, body, _ in channel_env.requests
            ):
                await asyncio.sleep(0.01)
        texts = [message.get("text", "") for message in channel_env.messages]
        assert any("尚未受理" in text and "/use" not in text for text in texts)
        assert any("was not accepted" in text and "/use" not in text for text in texts)
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", Inbound(id="402", chat="88002")) is None
            settled_receipt = await store.receipt(conn, "tg", Inbound(id="403", chat="88003"))
            assert settled_receipt is not None
            count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 1
        stop.set()
        assert runner is not None
        await asyncio.wait_for(runner, 30)
        runner = None

        # Unlike polling, HTTP needs a live answer before the short deadline.
        service.settings.channel_lookup_timeout = 3
        raw = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "timestamp": int((line_young.selected_at.timestamp() + 9) * 1000),
                        "source": {"type": "user", "userId": "line-young"},
                        "message": {"type": "text", "id": "line-young-1", "text": "hello"},
                    }
                ]
            }
        ).encode()
        signature = base64.b64encode(
            hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
        ).decode()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            connected.clear()
            async with asyncio.TaskGroup() as group:
                post = group.create_task(
                    client.post(
                        "/channels/line/line",
                        content=raw,
                        headers={"X-Line-Signature": signature},
                    )
                )
                async with asyncio.timeout(10):
                    await connected.wait()
                    progress = service._ingress_progress[("line", "line-young", "line-young-1")]
                    if not progress.answered:
                        await progress.changed.wait()
                    assert progress.answered
                    assert not post.done()
            response = post.result()
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert "was not accepted" in response.text
        async with db.connection() as conn:
            assert (
                await store.receipt(conn, "line", Inbound(id="line-young-1", chat="line-young"))
                is None
            )
    finally:
        stop.set()
        if runner is not None and not runner.done():
            await asyncio.wait_for(runner, 30)
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.oracle_exclusive
async def test_replay_declines_while_the_receipt_notebook_is_silent(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switched chat declines a replay while the notebook that holds the receipt is silent."""
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    saved = db.path.read_text()
    try:
        event = Inbound(id="switched-replay", chat="123", text="hello")
        async with db.registry.connection("other") as conn, transaction(conn):
            previous = await store.bind(conn, "tg", "telegram", "123", role="writer")
            original = await store.accept(conn, previous, event)
        async with db.connection() as conn, transaction(conn):
            current = await store.bind(conn, "tg", "telegram", "123", role="writer")
        async with db.registry.connection("other") as conn, transaction(conn):
            await store.deselect(
                conn, "tg", "123", before_or_at=current.selected_at, winner_id=current.id
            )

        before, other = saved.split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)
        service.settings.channel_lookup_timeout = 0.3
        service.settings.channel_database_timeout = 4

        started = time.monotonic()
        declined = await service.receive("tg", event)
        assert peers
        assert time.monotonic() - started >= service.settings.channel_database_timeout
        assert declined["state"] == "unavailable"
        assert "was not accepted" in json.dumps(declined["response"])
        assert "/use" not in json.dumps(declined["response"])
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", event) is None
            count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 0

        db.path.write_text(saved)
        replay = await service.receive("tg", event)
        assert replay["notebook"] == "other"
        assert replay["id"] == original["id"]
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", event) is None
        async with db.registry.connection("other") as conn:
            count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 1
    finally:
        db.path.write_text(saved)
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.oracle_exclusive
async def test_every_notebook_refusing_holds_the_message(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every notebook refusing the registry connection still leaves the message unacknowledged."""
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    peers: list[asyncio.StreamWriter] = []

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    saved = db.path.read_text()
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "123", role="writer")
        # The sandbox writes `dsn = "..."`; extra notebooks write `dsn="..."`.
        refused = re.sub(r'dsn\s*=\s*"[^"]*"', f'dsn="127.0.0.1:{port}/FREEPDB1"', saved)
        db.path.write_text(refused)
        event = Inbound(id="all-refused", chat="123", text="hello")
        with pytest.raises(NotebookUnavailableError, match="Cannot check channel receipts"):
            await service.receive("tg", event)
        assert "was not accepted" not in json.dumps(channel_env.messages)
        db.path.write_text(saved)
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", event) is None
    finally:
        db.path.write_text(saved)
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("peer", [True, False], ids=["another-answered", "none-answered"])
async def test_bound_chat_waits_for_migration(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, peer: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",)) if peer else []
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await execute(conn, "delete from schema_migration_steps where version=48")
            await execute(conn, "delete from schema_migrations where version=48")
        assert (await db.registry.probe(db.slug, force=True)).state == "needs_migration"
        event = Inbound(id="before-migration", chat="123", text="question")
        if peer:
            result = await service.receive("tg", event)
            assert result["state"] == "unavailable"
            assert "was not accepted" in json.dumps(result["response"])
        else:
            with pytest.raises(NotebookUnavailableError):
                await service.receive("tg", event)
        for slug in await db.registry.entries():
            async with db.registry.connection(slug) as conn:
                assert await store.receipt(conn, "tg", event) is None
                assert await one(conn, "select count(*) n from channel_inbox") == {"n": 0}
                assert await one(conn, "select count(*) n from channel_deliveries") == {"n": 0}
        async with db.connection() as conn:
            assert (await store.binding(conn, target.id)).last_activity == target.last_activity
            assert await migrations.migrate(conn) == [48]
        after = Inbound(id="after-migration", chat="123", text="next question")
        accepted = await service.receive("tg", after)
        assert accepted["state"] == "queued"
        assert accepted["notebook"] == db.slug
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", after) is not None
    finally:
        await service.close()
        if users:
            await _drop_extra_users(db, users)


async def require_peer_migration(db: Sandbox) -> None:
    async with db.registry.connection("other") as conn, transaction(conn):
        await execute(conn, "delete from schema_migration_steps where version=48")
        await execute(conn, "delete from schema_migrations where version=48")
    assert (await db.registry.probe("other", force=True)).state == "needs_migration"


@pytest.mark.parametrize("selection", ["pair", "use", "bind"])
async def test_selection_ignores_unrelated_unready_peer(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    from pydantic import SecretStr

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        await require_peer_migration(db)
        if selection == "bind":
            db.registry.settings.owner_token = SecretStr("owner-test")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(create_app(registry=db.registry)),
                base_url="http://local",
            ) as client:
                response = await client.post(
                    "/api/v1/notebooks/test/channels/bind",
                    headers={"Authorization": "Bearer owner-test"},
                    json={"account": "tg", "chat": "999"},
                )
            assert response.status_code == 201
        else:
            async with db.connection() as conn, transaction(conn):
                if selection == "pair":
                    code = await store.pair_code(conn, "tg", "writer")
                    command = f"/pair {code.code}"
                else:
                    old = await store.bind(conn, "tg", "telegram", "999")
                    await store.deselect(
                        conn, "tg", "999", before_or_at=old.selected_at, winner_id=old.id + "z"
                    )
                    command = "/use test"
            result = await service.receive("tg", Inbound(id="select", chat="999", text=command))
            assert result["state"] == "completed" and result["notebook"] == "test"

        async with db.connection() as conn:
            [target] = await store.bindings(conn, "tg", "999")
        assert target.is_selected
        key = ("other", "tg", "999")
        pending = key in service._pending_deselections
        timed = await service.receive(
            "tg",
            Inbound(
                id="q1", chat="999", text="question", timestamp=target.selected_at.timestamp() + 2
            ),
        )
        undated = await service.receive("tg", Inbound(id="q2", chat="999", text="another"))
        async with db.connection() as conn, transaction(conn):
            await store.unbind(conn, target.id)
        unbound = await service.receive("tg", Inbound(id="q3", chat="999", text="hello"))
        assert [timed["state"], undated["state"], unbound["state"]] == [
            "queued",
            "queued",
            "unpaired",
        ]
        assert timed["notebook"] == undated["notebook"] == "test"
        assert "/pair" in json.dumps(unbound["response"])
        assert not pending and key not in service._pending_deselections
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_empty_peer_cleanup_skips_probe_and_write(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime

    from test_channels import run_channel_tick

    from glm.db.sql import Connection
    from glm.jobs.worker import Worker

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "999")
        key = ("other", "tg", "999")
        calls: list[str] = []
        probe = db.registry.probe
        deselect = store.deselect

        async def watch_probe(slug: str, **kwargs: bool) -> DatabaseInfo:
            if slug == "other":
                calls.append("probe")
            return await probe(slug, **kwargs)

        async def watch_write(
            conn: Connection,
            account: str,
            chat: str,
            *,
            before_or_at: datetime,
            winner_id: str = "",
        ) -> None:
            calls.append("write")
            await deselect(conn, account, chat, before_or_at=before_or_at, winner_id=winner_id)

        with monkeypatch.context() as patch:
            patch.setattr(db.registry, "probe", watch_probe)
            patch.setattr(store, "deselect", watch_write)
            await service.propagate_selection("test", target)
            assert not calls and key not in service._pending_deselections

            await require_peer_migration(db)
            calls.clear()  # The fixture forced a probe to verify the migration state.
            await service.propagate_selection("test", target)
            assert not calls and key not in service._pending_deselections

            # Cleanup left over from an outage can be encountered on receipt lookup
            # or by the background retry, without another selection.
            service._remember_deselection(*key, target.selected_at, target.id)
            result = await service.receive("tg", Inbound(id="pending", chat="999", text="/new"))
            assert result["notebook"] == "test"
            assert not calls and key not in service._pending_deselections

            service._remember_deselection(*key, target.selected_at, target.id)
            service._selection_retry_interval = 0.01
            await asyncio.wait_for(service._retry_deselections(), 5)
            assert not calls and key not in service._pending_deselections

        await run_channel_tick(Worker(db.registry))
        async with db.connection() as conn:
            assert await one(conn, "select state from jobs where kind='channel.deselect'") == {
                "state": "succeeded"
            }
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_selected_unready_peer_stays_pending(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service._selection_retry_interval = 300
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", "999")
        await require_peer_migration(db)
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", "999")

        probe = db.registry.probe
        sessions_at_probe: list[int] = []

        async def watch_sessions(slug: str, **kwargs: bool) -> DatabaseInfo:
            sessions_at_probe.append((await db.registry.pool(slug)).busy)
            return await probe(slug, **kwargs)

        monkeypatch.setattr(db.registry, "probe", watch_sessions)
        await service.propagate_selection("test", target)
        assert sessions_at_probe == [0]
        key = ("other", "tg", "999")
        assert key in service._pending_deselections
        event = Inbound(id="held", chat="999", text="question")
        assert (await service.receive("tg", event))["state"] == "unavailable"
        assert key in service._pending_deselections
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, old.id)).is_selected
            assert await store.receipt(conn, "tg", event) is None
            assert await migrations.migrate(conn) == [48]
        await db.registry.probe("other", force=True)
        accepted = await service.receive("tg", Inbound(id="after", chat="999", text="question"))
        assert accepted["notebook"] == "test"
        assert not any(sessions_at_probe)
        assert key not in service._pending_deselections
        async with db.registry.connection("other") as conn:
            assert not (await store.binding(conn, old.id)).is_selected
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_restoring_peer_keeps_deselection_and_receipt(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any
    from unittest.mock import AsyncMock

    from test_channels import run_channel_tick

    from glm.archive import fence
    from glm.jobs.worker import Worker
    from glm.store import archive_fence

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service._selection_retry_interval = 300
    worker = Worker(db.registry)
    event = Inbound(id="already-done", chat="555", text="earlier")
    key = ("other", "tg", event.chat)
    saved: dict[str, dict[str, Any]] = {}

    @fence.maintenance
    async def empty_peer() -> None:
        async with db.registry.connection("other") as conn:
            for table in ("channel_bindings", "channel_inbox"):
                row = await one(conn, f"select * from {table}")
                assert row
                saved[table] = row
            async with transaction(conn):
                await archive_fence.close(conn)
            async with transaction(conn):
                await execute(conn, "delete from channel_inbox")
                await execute(conn, "delete from channel_bindings")

    @fence.maintenance
    async def reload_peer() -> None:
        async with db.registry.connection("other") as conn:
            async with transaction(conn):
                for table, row in saved.items():
                    columns = ",".join(row)
                    values = ",".join(f":{name}" for name in row)
                    await execute(conn, f"insert into {table} ({columns}) values ({values})", row)
            async with transaction(conn):
                await archive_fence.reopen(conn)

    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            old = await store.bind(conn, "tg", "telegram", event.chat)
            original = await store.accept(conn, old, event, {"parts": ["already answered"]})
        await run_channel_tick(worker)  # Settle the original selection's own cleanup.
        await empty_peer()
        assert (await db.registry.probe("other", force=True)).state == "needs_migration"

        deselect = AsyncMock(wraps=store.deselect)
        monkeypatch.setattr(store, "deselect", deselect)
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "tg", "telegram", event.chat)
        await service.propagate_selection("test", target)
        pending = key in service._pending_deselections
        await run_channel_tick(worker)
        replay = await service.receive("tg", event)
        async with db.connection() as conn:
            job = await one(conn, "select state,last_error from jobs where kind='channel.deselect'")
            duplicate = await store.receipt(conn, "tg", event)
        assert (
            pending,
            key in service._pending_deselections,
            job,
            replay["state"],
            bool(duplicate),
        ) == (
            True,
            True,
            {"state": "queued", "last_error": "deselect_peer_unreachable"},
            "unavailable",
            False,
        )
        deselect.assert_not_awaited()

        await reload_peer()
        assert (await db.registry.probe("other", force=True)).state == "ready"
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn, "update jobs set run_after=systimestamp where kind='channel.deselect'"
            )
        await run_channel_tick(worker)
        assert key not in service._pending_deselections
        async with db.connection() as conn:
            assert await one(conn, "select state from jobs where kind='channel.deselect'") == {
                "state": "succeeded"
            }
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, old.id)).deselected_at == target.selected_at
        recovered = await service.receive("tg", event)
        assert recovered["notebook"] == "other" and recovered["id"] == original["id"]
        deselect.assert_awaited_once()
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_cached_unbound_chat_requires_readable_fence(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.archive import fence
    from glm.store import archive_fence

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)

    @fence.maintenance
    async def remove_fence() -> None:
        async with db.registry.connection("other") as conn:
            await execute(conn, "rename archive_fence to missing_fence")

    try:
        first = await service.receive("tg", Inbound(id="first", chat="555", text="hi"))
        assert first["state"] == "unpaired" and ("tg", "555") in service.unknown
        async with db.registry.connection("other") as conn, transaction(conn):
            await archive_fence.close(conn)
        closed = await service.receive("tg", Inbound(id="closed", chat="555", text="hi"))
        await remove_fence()
        missing = await service.receive("tg", Inbound(id="missing", chat="555", text="hi"))
        assert [closed["state"], missing["state"]] == ["unavailable", "unavailable"]
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_locate_ignores_empty_unready_peer_except_for_pairing(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_channels import settle

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            code = await store.pair_code(conn, "tg", "writer")
        await require_peer_migration(db)
        probe = db.registry.probe
        probes: list[tuple[str, int]] = []

        async def watch_probe(slug: str, **kwargs: bool) -> DatabaseInfo:
            probes.append((slug, (await db.registry.pool(slug)).busy))
            return await probe(slug, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(db.registry, "probe", watch_probe)
            use = await service.receive("tg", Inbound(id="use", chat="fresh", text="/use test"))
            use_probes = probes.copy()
            pair = Inbound(id="pair", chat="fresh", text=code.message)
            declined = await service.receive("tg", pair)
        assert declined["state"] == "unavailable"
        assert "Could not check that pairing code" in json.dumps(declined["response"])
        assert ("other", 0) in probes and not any(busy for _, busy in probes)
        async with db.registry.connection("other") as conn:
            assert await store.pairing_available(conn, code.code, "tg")
            assert await store.receipt(conn, "tg", pair) is None

        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "bound")
        listing = await service.receive("tg", Inbound(id="list", chat="bound", text="/notebooks"))
        await settle(db)
        async with db.connection() as conn:
            parts = (await store.inbox(conn, listing["id"]))["response"]["parts"]
        assert (use["state"], use_probes, parts) == ("unpaired", [], ["test"])
        assert "/pair" in json.dumps(use["response"])

        async with db.registry.connection("other") as conn:
            assert await migrations.migrate(conn) == [48]
        paired = await service.receive("tg", pair)
        assert paired["state"] == "completed" and paired["notebook"] == "other"
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("bound", [False, True], ids=["empty", "bound"])
async def test_locate_rechecks_cached_peer_during_restore(
    db: Sandbox, channel_env: Platforms, bound: bool
) -> None:
    from glm.store import archive_fence

    service = Runtime(db.registry, clock=lambda: 0.0)
    event = Inbound(id="use", chat="fresh", text="/use test")
    try:
        assert (await db.registry.probe(db.slug, force=True)).state == "ready"
        if bound:
            async with db.connection() as conn, transaction(conn):
                await store.bind(conn, "tg", "telegram", event.chat)
        [before] = await service.locate("tg", event)
        assert before.status == ("bound" if bound else "not_bound")
        async with db.connection() as conn, transaction(conn):
            await archive_fence.close(conn)
        [restoring] = await service.locate("tg", event)
        assert restoring.status == "unknown"
    finally:
        await service.close()


async def test_unbound_chat_ignores_remembered_needs_migration(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unbound chat gets the pair prompt; a remembered needs_migration does not decide it."""
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = Runtime(db.registry)
    located = False
    try:
        service.registry._readiness["other"] = (
            time.monotonic() + 2,
            DatabaseInfo(slug="other", state="needs_migration"),
        )
        original = service.locate

        async def spy(account: str, event: Inbound):
            nonlocal located
            located = True
            return await original(account, event)

        monkeypatch.setattr(service, "locate", spy)
        result = await service.receive("tg", Inbound(id="unbound", chat="nowhere", text="hello"))
        assert result["state"] == "unpaired", result
        assert "pairing code" in json.dumps(result["response"])
        assert "was not accepted" not in json.dumps(result["response"])
        assert not located
        assert service.registry._readiness["other"][1].state == "needs_migration"
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_unreachable_marked_notebook_answering_lookup_accepts_message(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = Runtime(db.registry)
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "123", role="writer")
        service._mark_unreachable("test")
        result = await service.receive(
            "tg", Inbound(id="reachable-on-lookup", chat="123", text="hi")
        )
        assert result["state"] == "queued"
        assert result["notebook"] == "test"
        assert "test" not in service._unreachable
    finally:
        await service.close()


def _discord_snowflake(unix_seconds: int) -> str:
    """Discord snowflake whose time portion is exactly unix_seconds."""
    return str((unix_seconds * 1000 - 1_420_070_400_000) << 22)


async def test_adapters_stamp_the_platform_event_time(db: Sandbox, channel_env: Platforms) -> None:
    """Telegram uses message.date; a callback has none; Discord uses the snowflake."""
    service = runtime(db.registry)
    try:
        telegram = service.adapter("tg")
        stamped = telegram.receive(
            {
                "update_id": 1,
                "message": {
                    "message_id": 7,
                    "date": 1_700_000_000,
                    "edit_date": 1_700_000_099,
                    "text": "hello",
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42, "language_code": "en"},
                },
            }
        )
        assert len(stamped) == 1
        assert stamped[0].timestamp == 1_700_000_000
        undated = telegram.receive(
            {
                "update_id": 2,
                "message": {
                    "message_id": 8,
                    "text": "hello",
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                },
            }
        )
        assert len(undated) == 1 and undated[0].timestamp is None
        callback = telegram.receive(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cb-1",
                    "from": {"id": 42, "language_code": "en"},
                    "data": "1",
                    "message": {
                        "message_id": 9,
                        "date": 1_700_000_000,
                        "text": "old",
                        "chat": {"id": 123, "type": "private"},
                    },
                },
            }
        )
        assert len(callback) == 1
        assert callback[0].callback_query_id == "cb-1"
        assert callback[0].timestamp is None

        discord = service.adapter("discord")
        snowflake = _discord_snowflake(1_700_000_000)
        message = discord.receive(
            {
                "id": snowflake,
                "channel_id": "123",
                "content": "hello",
                "author": {"id": "42"},
            }
        )
        assert len(message) == 1
        assert message[0].timestamp == 1_700_000_000
        plain = discord.receive(
            {"id": "d1", "channel_id": "123", "content": "hello", "author": {"id": "42"}}
        )
        assert len(plain) == 1 and plain[0].timestamp is None
        interaction = discord.receive(
            {
                "t": "INTERACTION_CREATE",
                "d": {
                    "id": snowflake,
                    "application_id": "999",
                    "type": 2,
                    "channel_id": "123",
                    "guild_id": "456",
                    "locale": "en-US",
                    "user": {"id": "42"},
                    "data": {
                        "name": "ask",
                        "options": [{"name": "text", "type": 3, "value": "hello"}],
                    },
                },
            }
        )
        assert len(interaction) == 1
        assert interaction[0].id == snowflake
        assert interaction[0].chat == "123"
        assert interaction[0].timestamp == 1_700_000_000
    finally:
        await service.close()


@pytest.mark.oracle_exclusive
@pytest.mark.parametrize("outage", ["refused", "silent"])
async def test_pair_and_use_are_decided_where_they_land(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    """`/pair` and `/use` proceed while another notebook refuses or stays silent.

    The outage is the one `test_established_binding_proceeds_during_peer_outage` uses:
    `registry.connection` meets a closed port or a peer that accepts and sends nothing.
    """
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service._selection_retry_interval = 300
    peers: list[asyncio.StreamWriter] = []
    connected = asyncio.Event()

    def accept_silently(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)
        connected.set()

    server = await asyncio.start_server(accept_silently, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    if outage == "refused":
        server.close()
        await server.wait_closed()
    saved = db.path.read_text()
    try:
        async with db.connection() as conn, transaction(conn):
            home = await store.bind(conn, "tg", "telegram", "use-chat", role="writer")
            code_here = await store.pair_code(conn, "tg", "writer")
        async with db.registry.connection("other") as conn, transaction(conn):
            away = await store.bind(conn, "tg", "telegram", "use-chat", role="writer")
            code_away = await store.pair_code(conn, "tg", "writer")
        await service.propagate_selection("other", away)

        before, other = saved.split("\n[databases.other]\n", 1)
        other = other.replace(f'dsn="{db.config.dsn}"', f'dsn="127.0.0.1:{port}/FREEPDB1"', 1)
        db.path.write_text(before + "\n[databases.other]\n" + other)
        # Pair and use cancel even the local receipt scan at the short deadline.
        service.settings.channel_lookup_timeout = 3
        service.settings.channel_database_timeout = 10

        pair = Inbound(id=f"{outage}-pair", chat="pair-chat", text=f"/pair {code_here.code}")
        started = time.monotonic()
        async with asyncio.timeout(9), asyncio.TaskGroup() as group:
            task = group.create_task(service.receive("tg", pair))
            if outage == "silent":
                await connected.wait()
                assert not task.done(), "pair returned before channel_lookup_timeout"
        paired = task.result()
        elapsed = time.monotonic() - started
        if outage == "silent":
            assert elapsed >= service.settings.channel_lookup_timeout
        # Receipt lookup and deselection can each wait out a silent peer.
        assert elapsed < 2 * service.settings.channel_lookup_timeout + 2
        assert paired["notebook"] == "test"
        assert paired["state"] == "completed"
        assert "Paired with test" in paired["response"]["parts"][0]

        again = await service.receive("tg", pair)
        assert again["id"] == paired["id"]
        assert again["notebook"] == "test"
        async with db.connection() as conn:
            count = await one(
                conn,
                "select count(*) n from channel_inbox where event_id=:event",
                {"event": pair.id},
            )
            used = await one(
                conn,
                "select used_at from channel_pairings where code_hash=:hash",
                {"hash": store.digest(code_here.code)},
            )
        assert count and count["n"] == 1
        assert used and used["used_at"] is not None

        missing_code = Inbound(
            id=f"{outage}-missing-code", chat="other-chat", text=f"/pair {code_away.code}"
        )
        unavailable = await service.receive("tg", missing_code)
        assert unavailable["state"] == "unavailable"
        assert "notebook is unavailable" in json.dumps(unavailable["response"])
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", missing_code) is None

        switched = await service.receive(
            "tg", Inbound(id=f"{outage}-use", chat="use-chat", text="/use test")
        )
        assert switched["notebook"] == "test"
        assert switched["state"] == "completed"
        assert "Current notebook: test" in switched["response"]["parts"][0]
        async with db.connection() as conn:
            current = await store.binding(conn, home.id)
            assert current.is_selected
            use_count = await one(
                conn,
                "select count(*) n from channel_inbox where event_id=:event",
                {"event": f"{outage}-use"},
            )
        assert use_count and use_count["n"] == 1

        later = Inbound(
            id=f"{outage}-later",
            chat="use-chat",
            text="hello",
            timestamp=current.selected_at.timestamp() + 11,
        )
        accepted = await asyncio.wait_for(service.receive("tg", later), timeout=6)
        assert accepted["notebook"] == "test"
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", later)
        assert receipt is not None and receipt["id"] == accepted["id"]

        db.path.write_text(saved)
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, away.id)).is_selected
            unused = await one(
                conn,
                "select used_at from channel_pairings where code_hash=:hash",
                {"hash": store.digest(code_away.code)},
            )
        assert unused and unused["used_at"] is None
        restored = await service.receive("tg", missing_code)
        assert restored["notebook"] == "other"
        assert restored["state"] == "completed"
        async with db.registry.connection("other") as conn:
            assert (await store.binding(conn, away.id)).is_selected
            redeemed = await one(
                conn,
                "select used_at from channel_pairings where code_hash=:hash",
                {"hash": store.digest(code_away.code)},
            )
            away_rows = await one(conn, "select count(*) n from channel_inbox")
        assert redeemed and redeemed["used_at"] is not None
        assert away_rows and away_rows["n"] == 1

        cleared = await service.receive(
            "tg", Inbound(id=f"{outage}-clear", chat="use-chat", text="hello")
        )
        assert cleared["notebook"] == "test"
        async with db.registry.connection("other") as conn:
            assert not (await store.binding(conn, away.id)).is_selected
    finally:
        db.path.write_text(saved)
        server.close()
        for peer in peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in peers), return_exceptions=True)
        await server.wait_closed()
        await service.close()
        await _drop_extra_users(db, users)
