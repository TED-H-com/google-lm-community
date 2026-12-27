"""First-seen order must not override earlier same-chat IDs in the current window."""

# ruff: noqa: F811
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows, transaction
from glm.store import channels as store


async def test_newly_visible_earlier_id_blocks_previously_seen_later_same_chat_update(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123")
    adapter = service.adapter("tg")
    parse = adapter.receive
    later = telegram("later A", 520)
    earlier = telegram("earlier A", 510)
    channel_env.updates[:] = [later]
    recovered_later = False
    attempted: list[int] = []

    def hold(update: dict[str, Any]) -> list[Inbound]:
        uid = update["update_id"]
        attempted.append(uid)
        if uid == 510 or (uid == 520 and not recovered_later):
            raise NotebookUnavailableError("injected update deferral")
        return parse(update)

    monkeypatch.setattr(adapter, "receive", hold)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered_later
        assert data.get("offset") is None
        if count == 2:
            assert attempted == [520]
            recovered_later = True
            # Each response is sorted. The first response started later than expected.
            channel_env.updates[:] = [earlier, later]
        return count == 3

    try:
        await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            receipts = await rows(conn, "select event_id from channel_inbox order by event_id")
        assert not receipts, (
            f"same-chat 520 accepted while 510 unfinished: attempts={attempted}, "
            f"receipts={[row['event_id'] for row in receipts]}"
        )
    finally:
        await service.close()


async def test_retained_order_precedes_lower_ids_in_the_current_window(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    completed: list[str] = []
    channel_env.updates[:] = [telegram("old A", 1001)]

    def hold(update: dict[str, Any]) -> list[Inbound]:
        if not recovered:
            raise NotebookUnavailableError("injected deferral")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        assert data.get("offset") == (102 if count == 4 else None)
        if count == 2:
            channel_env.updates[:] = [telegram("later A", 501)]
        if count == 3:
            recovered = True
            channel_env.updates[:] = [telegram("new A", 101)]
        return count == 4

    try:
        await drive(service, monkeypatch, inspect)
        assert completed == ["1001", "501", "101"]
        # Neither saved completion is acknowledged by the lower new window's offset.
        assert set(service._accepted_ingress) == {("tg", "123", "1001"), ("tg", "123", "501")}
    finally:
        await service.close()
