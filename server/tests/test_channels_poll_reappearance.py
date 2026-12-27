"""A saved update can still be returned while the Telegram offset remains below it."""

# ruff: noqa: F811
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows


async def test_completed_retained_update_is_not_sent_again_when_it_reappears(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    channel_env.retry_after = 0
    channel_env.faults["sendMessage"] = [429]
    first = telegram("A", 501)
    other = telegram("B", 600, 456)
    channel_env.updates[:] = [first, other]
    completed: list[str] = []
    offsets: list[int | None] = []

    def hold_other(update: dict[str, Any]) -> list[Inbound]:
        if update["update_id"] == 600:
            raise NotebookUnavailableError("injected independent chat outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "receive", hold_other)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        offsets.append(data.get("offset"))
        if count == 2:
            assert not channel_env.messages
            channel_env.updates[:] = [other]
        if count == 3:
            assert completed == ["501"] and len(channel_env.messages) == 1
            assert ("tg", "123", "501") in service._accepted_ingress
            # Completion in retained memory must not acknowledge a future redelivery.
            assert data.get("offset") is None
            channel_env.updates[:] = [first, other]
        if count == 4:
            assert data.get("offset") == 502
            assert ("tg", "123", "501") not in service._accepted_ingress
        return count == 4

    try:
        await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            assert not await rows(conn, "select id from channel_inbox")
        assert completed == ["501"] and len(channel_env.messages) == 1, (
            f"completed={completed}, platform replies={len(channel_env.messages)}, "
            f"offsets={offsets}"
        )
    finally:
        await service.close()


async def test_audited_retained_poison_does_not_get_three_more_attempts_on_reappearance(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse = adapter.receive
    first = telegram("poison A", 501)
    other = telegram("B", 600, 456)
    channel_env.updates[:] = [first, other]
    tries = 0

    def poison_and_hold(update: dict[str, Any]) -> list[Inbound]:
        nonlocal tries
        if update["update_id"] == 600:
            raise NotebookUnavailableError("injected independent chat outage")
        if update["update_id"] == 501:
            tries += 1
            raise ValueError("injected poison update")
        return parse(update)

    monkeypatch.setattr(adapter, "receive", poison_and_hold)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == 2:
            channel_env.updates[:] = [other]
        if count == 4:
            assert tries == 3 and data.get("offset") is None
            async with db.connection() as conn:
                records = await rows(
                    conn, "select id from audit_log where action='channel.update_skipped'"
                )
            assert len(records) == 1
            channel_env.updates[:] = [first, other]
        return count == 7

    try:
        await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            records = await rows(
                conn, "select id from audit_log where action='channel.update_skipped'"
            )
        assert tries == 3 and len(records) == 1, (
            f"processing attempts={tries}, durable skip audits={len(records)}"
        )
    finally:
        await service.close()


async def test_retained_completion_bound_evicts_oldest_without_acknowledging_it(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.001
    stamp = 0.0
    service.clock = lambda: stamp
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    phase = 0
    completed: list[str] = []
    channel_env.updates[:] = [telegram("A", uid) for uid in range(1000, 1100)]

    def hold(update: dict[str, Any]) -> list[Inbound]:
        uid = update["update_id"]
        if phase == 1 or (uid == 50 and phase < 6) or (uid == 1100 and phase == 3):
            raise NotebookUnavailableError("injected deferral")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal phase, stamp
        phase = count
        assert data.get("offset") == (1101 if count == 7 else None)
        if count in {2, 4}:
            # Lower IDs cannot acknowledge the saved completions at 1000 and above.
            channel_env.updates[:] = [telegram("held B", 50, 456)]
        if count == 3:
            assert completed == list(map(str, range(1000, 1100)))
            channel_env.updates.append(telegram("A", 1100))
        if count == 5:
            assert completed == list(map(str, range(1000, 1101)))
            # Even eviction must not consume the runtime outcome before the offset passes.
            assert ("tg", "123", "1000") in service._accepted_ingress
            stamp = 400.0  # Done entries must protect reappearance past runtime cache expiry.
            channel_env.updates.extend(telegram("A", uid) for uid in (1000, 1001, 1100))
        if count == 6:
            # Only the oldest completion was evicted and is processed afresh.
            assert completed == [*map(str, range(1000, 1101)), "1000"]
        return count == 7

    caplog.set_level(logging.DEBUG, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        assert completed == [*map(str, range(1000, 1101)), "1000", "50"]
        evicted = [
            r for r in caplog.records if "Forgetting oldest completed Telegram" in r.getMessage()
        ]
        assert len(evicted) == 1 and evicted[0].levelno == logging.DEBUG
        assert "update 1000 on account tg" in evicted[0].getMessage()
        assert "limit of 100" in evicted[0].getMessage()
        assert "Telegram already dropped it" in evicted[0].getMessage()
        assert not service._accepted_ingress
        async with db.connection() as conn:
            assert not await rows(conn, "select id from channel_inbox")
    finally:
        await service.close()
