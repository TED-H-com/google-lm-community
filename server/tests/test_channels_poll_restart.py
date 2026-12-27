"""Command scan limits also apply to receipt-backed replay bursts after restart."""

# ruff: noqa: F811
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import Runtime
from glm.channels.text import say
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows, transaction
from glm.store import channels as store


@pytest.mark.parametrize("command", ["pair", "use"])
async def test_restart_throttles_eleventh_replayed_command_without_changing_receipts_or_jobs(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    updates: list[dict[str, Any]] = []
    sent_ids: list[str] = []
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "456")
        for uid in range(502, 513):
            text = "/use test"
            if command == "pair":
                code = await store.pair_code(conn, "tg", "writer")
                text = f"/pair {code.code}"
            updates.append(telegram(text, uid, 456))

    async def run_once(*, restart: bool) -> list[dict[str, Any]]:
        service = Runtime(db.registry)
        service.settings.channel_poll_backoff = 0.01
        stamp = 0.0
        service.clock = lambda: stamp
        adapter = service.adapter("tg")
        parse = adapter.receive
        receive = service.receive
        send = adapter.send
        results: list[dict[str, Any]] = []
        channel_env.updates[:] = [telegram("held", 501)] + (updates if restart else [])

        def hold(update: dict[str, Any]) -> list[Inbound]:
            if update["update_id"] == 501:
                raise NotebookUnavailableError("injected held chat")
            return parse(update)

        async def record(account: str, event: Inbound) -> dict[str, Any]:
            result = await receive(account, event)
            results.append(result)
            return result

        async def record_send(event: Inbound, *args: Any, **kwargs: Any) -> Any:
            sent_ids.append(event.id)
            return await send(event, *args, **kwargs)

        async def inspect(count: int, data: dict[str, Any]) -> bool:
            nonlocal stamp
            assert data.get("offset") is None
            if restart:
                return count == 2
            # Eleven real successful commands, each arriving over a minute apart,
            # accumulate in the same unacknowledged window without hitting a limit.
            stamp = float(count * 61)
            if count <= len(updates):
                channel_env.updates.append(updates[count - 1])
            return count == len(updates) + 1

        with monkeypatch.context() as patch:
            patch.setattr(adapter, "receive", hold)
            patch.setattr(service, "receive", record)
            patch.setattr(adapter, "send", record_send)
            try:
                await drive(service, patch, inspect)
            finally:
                await service.close()
        return results

    first = await run_once(restart=False)
    assert len(first) == 11 and all(result["state"] == "completed" for result in first)
    assert not channel_env.messages
    async with db.connection() as conn:
        before = await rows(conn, "select id,kind from jobs order by id")
        receipts = await rows(conn, "select * from channel_inbox order by id")
        bindings = await rows(conn, "select * from channel_bindings order by id")
    replay = await run_once(restart=True)
    async with db.connection() as conn:
        assert await rows(conn, "select id,kind from jobs order by id") == before
        assert await rows(conn, "select * from channel_inbox order by id") == receipts
        assert await rows(conn, "select * from channel_bindings order by id") == bindings
    assert len(receipts) == len(replay) == 11
    assert [result["id"] for result in replay[:10]] == [result["id"] for result in first[:10]]
    assert all(result["state"] == "completed" for result in replay[:10])
    assert replay[10]["state"] == "throttled" and "id" not in replay[10]
    assert len(channel_env.messages) == 1
    assert channel_env.messages[0]["chat_id"] == "456"
    assert sent_ids == ["512"]
    assert channel_env.messages[0]["text"] == say("command_busy", "zh-Hant")
    assert channel_env.messages[0]["text"] == replay[10]["response"]["parts"][0]
