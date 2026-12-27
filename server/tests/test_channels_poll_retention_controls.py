"""Checks for unfinished reappearance and overflow with blocked same-chat followers."""

# ruff: noqa: F811
import logging
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows


async def test_unfinished_reappearance_preserves_order_attempts_and_failed_audit(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse, audit = adapter.receive, service.audit_skipped_update
    first, follower, other = (
        telegram("poison A", 501),
        telegram("later A", 520),
        telegram("B", 600, 456),
    )
    channel_env.updates[:] = [first, follower, other]
    tries = 0
    audits = 0

    def poison(update: dict[str, Any]) -> list[Inbound]:
        nonlocal tries
        if update["update_id"] == 501:
            tries += 1
            raise ValueError("injected poison update")
        return parse(update)

    async def defer_first_audit(account: str, uid: int | str, error: str) -> dict[str, Any]:
        nonlocal audits
        audits += 1
        if audits == 1:
            raise NotebookUnavailableError("injected audit outage")
        return await audit(account, uid, error)

    monkeypatch.setattr(adapter, "receive", poison)
    monkeypatch.setattr(service, "audit_skipped_update", defer_first_audit)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        assert data.get("offset") == (601 if count == 5 else None)
        if count in {2, 4}:
            channel_env.updates[:] = [follower, other]
        if count == 3:
            channel_env.updates[:] = [first, follower, other]
        if count in {2, 3, 4}:
            assert [message["chat_id"] for message in channel_env.messages] == ["456"]
        return count == 5

    try:
        await drive(service, monkeypatch, inspect)
        assert tries == 3 and audits == 2
        assert [message["chat_id"] for message in channel_env.messages] == ["456", "123"]
        async with db.connection() as conn:
            records = await rows(
                conn, "select detail from audit_log where action='channel.update_skipped'"
            )
        assert len(records) == 1 and records[0]["detail"]["update_id"] == 501
        assert not service._accepted_ingress
    finally:
        await service.close()


async def test_overflow_drops_oldest_current_head_before_releasing_saved_followers(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    channel_env.updates[:] = [telegram("A", uid) for uid in range(1, 101)]
    recovered = False
    attempted: list[int] = []
    completed: list[str] = []

    def hold(update: dict[str, Any]) -> list[Inbound]:
        attempted.append(update["update_id"])
        if not recovered:
            raise NotebookUnavailableError("injected chat outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        assert data.get("offset") == (103 if count == 6 else None)
        if count == 2:
            channel_env.updates[:] = [telegram("A", 1), telegram("A", 101)]
        if count == 3:
            channel_env.updates[:] = [telegram("A", 1)]
        if count == 4:
            assert attempted == [1, 1, 1]
            # The retained set already holds 2..101. Incoming 1 is oldest of all.
            channel_env.updates.clear()
        if count == 5:
            assert attempted == [1, 1, 1, 2]
            recovered = True
            channel_env.updates[:] = [telegram("A", 102)]
        return count == 6

    caplog.set_level(logging.INFO, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        assert completed == list(map(str, range(2, 103)))
        lost = [record for record in caplog.records if "is lost:" in record.getMessage()]
        assert len(lost) == 1 and "update 1 on account" in lost[0].getMessage()
        assert lost[0].levelno == logging.WARNING
        assert sum("now kept only in this process" in r.getMessage() for r in caplog.records) == 100
        assert not service._accepted_ingress
    finally:
        await service.close()
