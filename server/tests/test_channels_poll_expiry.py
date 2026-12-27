"""Review regressions for a previously fetched update disappearing at Telegram."""

# ruff: noqa: F811
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound
from glm.db.sql import rows


async def test_expired_unfinished_head_is_not_passed_or_overtaken(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.retry_after = 0
    channel_env.faults["sendMessage"] = [429]
    channel_env.updates[:] = [telegram("old A", 501), telegram("B", 510, 456)]
    completed: list[str] = []
    offsets: list[int | None] = []
    receive = service.receive

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        offsets.append(data.get("offset"))
        if count == 2:
            assert completed == ["510"]
            assert data.get("offset", 0) <= 501
            # Telegram expires the old head while the newer updates still exist.
            # Its send failure has now recovered; the saved old A could be retried.
            channel_env.updates[:] = [telegram("B", 510, 456), telegram("new A", 520)]
        return count == 3

    try:
        await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            assert not await rows(conn, "select id from channel_inbox")
            assert not await rows(
                conn, "select id from audit_log where action='channel.update_skipped'"
            )
        recovered_in_order = "501" in completed and (
            "520" not in completed or completed.index("501") < completed.index("520")
        )
        assert recovered_in_order or ("520" not in completed and (offsets[-1] or 0) <= 501), (
            f"unfinished 501 was lost: completed={completed}, offsets={offsets}"
        )
    finally:
        await service.close()


async def test_expired_payloads_warn_once_and_keep_chat_order_until_recovery(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from glm.channels.adapters.telegram import Telegram

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    stamp = 0.0
    service.clock = lambda: stamp
    channel_env.retry_after = 0
    channel_env.updates[:] = [
        telegram("old A", 501),
        telegram("blocked A", 502),
        telegram("B", 510, 456),
    ]
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call, receive = adapter.call, service.receive
    failures = 0
    completed: list[str] = []

    async def fail_head(method: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        nonlocal failures
        if method == "sendMessage" and data and data["chat_id"] == "123" and failures < 3:
            failures += 1
            channel_env.faults["sendMessage"] = [429]
        return await call(method, data, **kwargs)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "call", fail_head)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal stamp
        stamp = float((count - 1) * 70)
        assert data.get("offset") == [None, None, 521, None, 541][count - 1]
        if count == 2:
            assert completed == ["510"]
            channel_env.updates[:] = [telegram("B", 510, 456), telegram("new B", 520, 456)]
        if count == 3:
            assert completed == ["510", "520"]
            channel_env.updates[:] = [telegram("new A", 530), telegram("new B", 540, 456)]
        if count == 4:
            assert completed == ["510", "520", "540"]
        return count == 5

    caplog.set_level(logging.INFO, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        assert completed == ["510", "520", "540", "501", "502", "530"]
        runner_logs = [r for r in caplog.records if r.name == "glm.channels.runner"]
        kept = [r for r in runner_logs if "now kept only in this process" in r.getMessage()]
        assert len(kept) == 2
        for log_record, uid in zip(kept, (501, 502), strict=True):
            assert log_record.levelno == logging.WARNING
            assert f"update {uid}" in log_record.getMessage()
            assert "chat ('chat', '123'), held for 70.0s" in log_record.getMessage()
            assert "lost on restart" in log_record.getMessage()
        assert any(
            "deferred" in r.getMessage() and "retained=2" in r.getMessage() for r in runner_logs
        )
        assert "retained=0" in runner_logs[-1].getMessage()
        assert not service._accepted_ingress
    finally:
        await service.close()


async def test_expired_payload_limit_loses_oldest_with_warning(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from glm.channels.types import NotebookUnavailableError

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    stamp = 0.0
    service.clock = lambda: stamp
    adapter = service.adapter("tg")
    parse, receive = adapter.receive, service.receive
    recovered = False
    attempted: list[int] = []
    completed: list[str] = []
    channel_env.updates[:] = [telegram("A", uid) for uid in range(1, 101)]

    def hold(update: dict[str, Any]) -> list[Inbound]:
        attempted.append(update["update_id"])
        if update["message"]["chat"]["id"] == 123 and not recovered:
            raise NotebookUnavailableError("injected outage")
        return parse(update)

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        result = await receive(account, event)
        completed.append(event.id)
        return result

    monkeypatch.setattr(adapter, "receive", hold)
    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal stamp, recovered
        stamp = float((count - 1) * 60)
        assert data.get("offset") == (131 if count == 5 else None)
        if count == 2:
            assert attempted == [1]
            channel_env.updates[:] = [telegram("A", 101), telegram("B", 110, 456)]
        if count == 3:
            assert attempted == [1, 1, 110]
            channel_env.updates.clear()
        if count == 4:
            assert attempted == [1, 1, 110, 2]  # Oldest was given up; next A now owns the chat.
            recovered = True
            channel_env.updates[:] = [telegram("A", 120), telegram("B", 130, 456)]
        return count == 5

    caplog.set_level(logging.INFO, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        assert completed == ["110", *map(str, range(2, 102)), "120", "130"]
        lost = [r for r in caplog.records if "is lost:" in r.getMessage()]
        assert len(lost) == 1 and lost[0].levelno == logging.WARNING
        assert (
            "update 1 on account tg, chat ('chat', '123'), held for 120.0s" in lost[0].getMessage()
        )
        assert "limit of 100 updates" in lost[0].getMessage()
        assert sum("now kept only in this process" in r.getMessage() for r in caplog.records) == 101
        assert any("retained=100" in r.getMessage() for r in caplog.records)
        assert not any("retained=101" in r.getMessage() for r in caplog.records)
    finally:
        await service.close()


@pytest.mark.parametrize("audit_outage", [False, True])
async def test_expired_poison_keeps_attempt_count_and_pending_audit(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, audit_outage: bool
) -> None:
    from glm.channels.types import NotebookUnavailableError

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    parse, audit = adapter.receive, service.audit_skipped_update
    attempts = 0
    audits = 0
    channel_env.updates[:] = [telegram("poison", 501), telegram("later A", 520)]
    expiry_pass = 4 if audit_outage else 3

    def poison(update: dict[str, Any]) -> list[Inbound]:
        nonlocal attempts
        if update["update_id"] == 501:
            attempts += 1
            raise ValueError("injected poison update")
        return parse(update)

    async def audit_after_recovery(account: str, uid: int | str, error: str) -> dict[str, Any]:
        nonlocal audits
        audits += 1
        if audit_outage and audits == 1:
            raise NotebookUnavailableError("injected audit outage")
        return await audit(account, uid, error)

    monkeypatch.setattr(adapter, "receive", poison)
    monkeypatch.setattr(service, "audit_skipped_update", audit_after_recovery)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == expiry_pass:
            channel_env.updates.pop(0)
            assert attempts == (3 if audit_outage else 2)
            assert not channel_env.messages
        assert data.get("offset") == (521 if count == expiry_pass + 1 else None)
        return count == expiry_pass + 1

    try:
        await drive(service, monkeypatch, inspect)
        assert attempts == 3 and audits == (2 if audit_outage else 1)
        assert len(channel_env.messages) == 1
        async with db.connection() as conn:
            entries = await rows(
                conn, "select detail from audit_log where action='channel.update_skipped'"
            )
        assert len(entries) == 1 and entries[0]["detail"]["update_id"] == 501
        assert entries[0]["detail"]["error_class"] == "ValueError"
    finally:
        await service.close()


async def test_stop_interrupts_wait_for_expired_payload(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio

    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call = adapter.call
    polls = 0
    pass_finished, stop = asyncio.Event(), asyncio.Event()
    channel_env.updates[:] = [telegram("A", 501)]

    async def observe(method: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        nonlocal polls
        if method == "getUpdates":
            polls += 1
            if polls == 2:
                channel_env.updates[:] = [telegram("B", 510, 456)]
        if method == "sendMessage" and data and data["chat_id"] == "123":
            channel_env.faults["sendMessage"] = [429]
            channel_env.retry_after = 120 if polls == 2 else 0
        result = await call(method, data, **kwargs)
        if method == "sendMessage" and data and data["chat_id"] == "456":
            pass_finished.set()
        return result

    monkeypatch.setattr(adapter, "call", observe)
    task = asyncio.create_task(poll(service, "tg", adapter, stop))
    try:
        await asyncio.wait_for(pass_finished.wait(), 5)
        await asyncio.sleep(0.05)
        assert "retained=1" in caplog.text
        stop.set()
        await asyncio.wait_for(task, 1)
        assert polls == 2
    finally:
        stop.set()
        await task
        await service.close()
