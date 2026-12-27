"""Exercise the documented idle ID reset with an offset-confirming localhost peer."""

# ruff: noqa: F811
import json
import logging
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from ingest_support import http_peer
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows, transaction
from glm.store import channels as store


class TelegramQueue(Platforms):
    """Only expiry or an offset confirmation removes an update from this fake queue."""

    def __init__(self) -> None:
        super().__init__()
        self.stamp = 0.0
        self.created: dict[int, float] = {}
        self.confirmed: list[int] = []
        self.expired: list[int] = []
        self.last_arrival: tuple[int, float] | None = None

    def enqueue(self, update_id: int, message_id: int) -> None:
        assert update_id not in self.created
        if self.last_arrival is not None:
            last_id, last_stamp = self.last_arrival
            assert update_id > last_id or self.stamp - last_stamp >= 7 * 86400
        update = telegram(f"message {message_id}", update_id)
        update["message"]["message_id"] = message_id
        self.created[update_id] = self.stamp
        self.last_arrival = update_id, self.stamp
        self.updates.append(update)

    def handle(
        self, path: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        if path.endswith("/getUpdates"):
            if (faults := self.faults.get("getUpdates")) and faults[0] >= 400:
                # This injected failure happens before Telegram receives a confirmation.
                return super().handle(path, body, headers)
            offset = json.loads(body).get("offset", 0)
            kept: list[dict[str, Any]] = []
            for update in self.updates:
                uid = update["update_id"]
                if self.stamp - self.created[uid] >= 86400:
                    self.expired.append(uid)
                elif uid < offset:
                    self.confirmed.append(uid)
                else:
                    kept.append(update)
            self.updates[:] = sorted(kept, key=lambda update: update["update_id"])
        # The standard localhost peer enforces the requested limit and ascending queue.
        return super().handle(path, body, headers)


@pytest.mark.parametrize("next_update_id", [100, 2000])
async def test_week_idle_random_id_is_received_before_being_confirmed(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, next_update_id: int
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    service.clock = lambda: peer.stamp
    peer.enqueue(1000, 1)
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123")

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == 2:
            peer.stamp = 1.0
        if count == 3:
            assert peer.confirmed == [1000]
            # Return an empty response after eight idle days before the next arrival,
            # giving the runner an iteration to observe the elapsed time.
            peer.stamp = float(8 * 86400)
        if count == 4:
            peer.enqueue(next_update_id, 2)
        return count == 5

    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(service.adapter("tg"), "root", root)
            await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            receipts = await rows(conn, "select event_id from channel_inbox order by event_id")
        received = [record["event_id"] for record in receipts]
        offsets = [
            payload.get("offset")
            for path, payload, _ in peer.requests
            if path.endswith("/getUpdates")
        ]
        assert received == ["1", "2"], (
            f"next update={next_update_id}, receipts={received}, offsets={offsets}, "
            f"confirmed={peer.confirmed}, expired={peer.expired}"
        )
        assert offsets == [None, 1001, None, None, next_update_id + 1]
    finally:
        await service.close()


async def test_busy_flow_sends_each_confirming_offset_once(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    peer.enqueue(10, 1)
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    completed: list[str] = []
    async with db.connection() as conn, transaction(conn):
        for chat in ("123", "456"):
            await store.bind(conn, "tg", "telegram", chat)

    def hold(update: dict[str, Any]) -> list[Inbound]:
        if update["update_id"] == 12 and not recovered:
            raise NotebookUnavailableError("injected chat outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        if count == 2:
            peer.enqueue(11, 2)
            peer.enqueue(12, 3)
            peer.updates[-1]["message"]["chat"]["id"] = 456
        if count in {3, 4}:
            peer.enqueue(count + 10, count + 1)
        if count == 5:
            assert completed == ["1", "2", "4", "5"]
            recovered = True
        if count in {1, 4, 5, 7}:
            assert "offset" not in data
        return count == 7

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)
    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(adapter, "root", root)
            await drive(service, monkeypatch, inspect)
        requests = [data for path, data, _ in peer.requests if path.endswith("/getUpdates")]
        assert [data.get("offset") for data in requests] == [None, 11, 12, None, None, 15, None]
        assert completed == ["1", "2", "4", "5", "3"]
        assert peer.confirmed == [10, 11, 12, 13, 14]
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from channel_inbox")) == 5
    finally:
        await service.close()


async def test_failed_confirming_request_retries_the_same_offset(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    peer.retry_after = 0
    peer.enqueue(10, 1)
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123")

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == 2:
            peer.faults["getUpdates"] = [503]
        if count == 3:
            assert not peer.confirmed
            assert data["offset"] == 11
        if count == 4:
            assert "offset" not in data
        return count == 4

    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(service.adapter("tg"), "root", root)
            await drive(service, monkeypatch, inspect)
        requests = [data for path, data, _ in peer.requests if path.endswith("/getUpdates")]
        assert [data.get("offset") for data in requests] == [None, 11, 11, None]
        assert peer.confirmed == [10]
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from channel_inbox")) == 1
            assert len(await rows(conn, "select id from jobs where kind='channel.inbound'")) == 1
    finally:
        await service.close()


async def test_rebased_period_keeps_old_unfinished_work_first(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    peer = TelegramQueue()
    service.clock = lambda: peer.stamp
    for uid, message_id, chat in ((1000, 1, 123), (1001, 2, 456), (1002, 3, 789)):
        peer.enqueue(uid, message_id)
        peer.updates[-1]["message"]["chat"]["id"] = chat
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    attempted: list[int] = []
    completed: list[str] = []
    async with db.connection() as conn, transaction(conn):
        for chat in ("123", "456", "789"):
            await store.bind(conn, "tg", "telegram", chat)

    def hold(update: dict[str, Any]) -> list[Inbound]:
        attempted.append(update["update_id"])
        if update["update_id"] == 1001 and not recovered:
            raise NotebookUnavailableError("injected old-period outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        if count == 3:
            assert peer.confirmed == [1000]
            peer.stamp = float(8 * 86400)
        if count == 4:
            assert peer.expired == [1001, 1002]
            attempted.clear()
            peer.enqueue(100, 4)
            peer.updates[-1]["message"]["chat"]["id"] = 456
            peer.enqueue(101, 5)
        if count == 5:
            assert attempted == [1001, 101]
            assert completed == ["1", "3", "5"]
            recovered = True
        return count == 6

    caplog.set_level(logging.INFO, logger="glm.channels.runner")
    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)
    try:
        async with http_peer(peer.handle) as root:
            monkeypatch.setattr(adapter, "root", root)
            await drive(service, monkeypatch, inspect)
        requests = [data for path, data, _ in peer.requests if path.endswith("/getUpdates")]
        assert [data.get("offset") for data in requests] == [None, 1001, None, None, None, 102]
        assert attempted == [1001, 101, 1001, 100]
        assert completed == ["1", "3", "5", "2", "4"]
        assert peer.confirmed == [1000, 100, 101]
        rebases = [r for r in caplog.records if "rebasing polling cursor" in r.getMessage()]
        assert len(rebases) == 1 and rebases[0].levelno == logging.INFO
        assert "from 1001 to 100" in rebases[0].getMessage()
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from channel_inbox")) == 5
    finally:
        await service.close()
