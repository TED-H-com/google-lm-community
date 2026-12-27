"""Valid expiry and idle-reset controls using the strict localhost Telegram queue."""

# ruff: noqa: F811
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from ingest_support import http_peer
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive
from test_channels_poll_idle import TelegramQueue

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows, transaction
from glm.store import channels as store


async def test_expired_old_epoch_finishes_before_lower_new_epoch_when_offset_is_zero(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    service.clock = lambda: peer.stamp
    peer.enqueue(1000, 1)
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    completed: list[str] = []
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123")

    def hold(update: dict[str, Any]) -> list[Inbound]:
        if update["update_id"] == 1000 and not recovered:
            raise NotebookUnavailableError("injected old-epoch outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        if count == 2:
            peer.stamp = float(8 * 86400)
        if count == 3:
            assert peer.expired == [1000] and not peer.updates
            assert not completed and data.get("offset") is None
            peer.enqueue(100, 2)
            recovered = True
        if count == 4:
            assert data.get("offset") == 101
        return count == 4

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)
    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(adapter, "root", root)
            await drive(service, monkeypatch, inspect)
        assert completed == ["1", "2"]
        assert peer.expired == [1000] and peer.confirmed == [100]
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from channel_inbox")) == 2
    finally:
        await service.close()


async def test_expired_same_chat_prefix_keeps_order_while_other_chat_advances(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    service.clock = lambda: peer.stamp
    for uid in (1000, 1001, 1002):
        peer.enqueue(uid, uid)
    peer.updates[-1] = telegram("old B", 1002, 456)
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    completed: list[str] = []
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123")
        await store.bind(conn, "tg", "telegram", "456")

    def hold(update: dict[str, Any]) -> list[Inbound]:
        if update["update_id"] == 1000 and not recovered:
            raise NotebookUnavailableError("injected old head outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        if count == 2:
            assert completed == ["1002"]
            peer.stamp = float(86401)
            peer.enqueue(1003, 1003)
            peer.enqueue(1004, 1004)
            peer.updates[-1] = telegram("new B", 1004, 456)
        if count == 3:
            assert peer.expired == [1000, 1001, 1002]
            assert completed == ["1002", "1004"] and data.get("offset") is None
            recovered = True
        if count == 4:
            assert data.get("offset") == 1005
        return count == 4

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)
    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(adapter, "root", root)
            await drive(service, monkeypatch, inspect)
        assert completed == ["1002", "1004", "1000", "1001", "1003"]
        assert peer.confirmed == [1003, 1004]
        assert not service._accepted_ingress
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from channel_inbox")) == 5
    finally:
        await service.close()
