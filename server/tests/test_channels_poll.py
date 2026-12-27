"""Telegram polling windows, using real Oracle receipts and the localhost platform peer."""

# ruff: noqa: F811
import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import oracledb
import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401

from glm.channels.adapters.telegram import Telegram
from glm.channels.runner import poll
from glm.channels.service import Runtime, runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import rows, transaction
from glm.store import channels as store


async def drive(
    service: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    inspect: Callable[[int, dict[str, Any]], Awaitable[bool]],
) -> None:
    """Inspect each real getUpdates request; True stops before processing its response."""
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call = adapter.call
    stop = asyncio.Event()
    count = 0
    failure: AssertionError | None = None

    async def observe(method: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        nonlocal count, failure
        if method == "getUpdates":
            count += 1
            assert data is not None
            try:
                if await inspect(count, data):
                    stop.set()
            except AssertionError as exc:
                failure = exc
                stop.set()
        result = await call(method, data, **kwargs)
        return [] if method == "getUpdates" and stop.is_set() else result

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "call", observe)
        try:
            async with asyncio.timeout(30):
                await poll(service, "tg", adapter, stop)
        finally:
            stop.set()
        if failure is not None:
            raise failure


async def test_other_chat_finishes_in_each_pass_and_is_not_reprocessed(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.retry_after = 0
    channel_env.faults["sendMessage"] = [429, 429]
    channel_env.updates[:] = [telegram("held", 501), telegram("question", 502, 456)]
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "456")
    received: list[str] = []
    receive = service.receive

    async def record(account: str, event: Inbound) -> dict[str, Any]:
        received.append(event.id)
        return await receive(account, event)

    monkeypatch.setattr(service, "receive", record)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == 2:
            assert received == ["501", "502"]
            assert ("tg", "456", "502") in service._accepted_ingress
            channel_env.updates.append(telegram("another question", 503, 456))
        if count == 3:
            assert received == ["501", "502", "501", "503"]
        if count == 4:
            assert received == ["501", "502", "501", "503", "501"]
            assert not service._accepted_ingress
        assert data.get("offset") == (504 if count == 4 else None)
        return count == 4

    try:
        await drive(service, monkeypatch, inspect)
        async with db.connection() as conn:
            inboxes = await rows(
                conn, "select event_id,job_id from channel_inbox order by event_id"
            )
        assert [r["event_id"] for r in inboxes] == ["502", "503"]
        assert all(r["job_id"] for r in inboxes)
        assert len(channel_env.messages) == 1
    finally:
        await service.close()


@pytest.mark.parametrize("callback", [False, True])
async def test_same_chat_waits_including_callbacks(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, callback: bool
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.retry_after = 0
    channel_env.faults["sendMessage"] = [429, 429]
    later = telegram("later", 503)
    if callback:
        later = {
            "update_id": 503,
            "callback_query": {"id": "callback", "message": later["message"], "data": "later"},
        }
    channel_env.updates[:] = [telegram("held", 501), telegram("other", 502, 456), later]

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        messages = [m for m in channel_env.messages if m["method"] == "sendMessage"]
        if count == 2:
            assert [m["chat_id"] for m in messages] == ["456"]
            assert not any(m["method"] == "answerCallbackQuery" for m in channel_env.messages)
        if count == 3:
            assert [m["chat_id"] for m in messages] == ["456", "123", "123"]
        assert data.get("offset") == (504 if count == 3 else None)
        return count == 3

    # The first two outbound calls are A's failed reply and B's successful reply.
    channel_env.faults["sendMessage"] = [429, 200]
    try:
        await drive(service, monkeypatch, inspect)
    finally:
        await service.close()


@pytest.mark.parametrize(
    "error", [NotebookUnavailableError, oracledb.Error, ConnectionError, TimeoutError, ValueError]
)
async def test_retryable_errors_allow_other_chats_and_poison_is_audited(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.updates[:] = [telegram("held", 501), telegram("other", 502, 456)]
    adapter = service.adapter("tg")
    receive = adapter.receive
    attempts = 0

    def fail(update: dict[str, Any]) -> list[Inbound]:
        nonlocal attempts
        if update["update_id"] == 501:
            attempts += 1
            if error is ValueError or attempts < 3:
                raise error("injected update failure")
        return receive(update)

    monkeypatch.setattr(adapter, "receive", fail)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count > 1:
            assert sum(m.get("chat_id") == "456" for m in channel_env.messages) == 1
        assert data.get("offset") == (503 if count == 4 else None)
        return count == 4

    try:
        await drive(service, monkeypatch, inspect)
        assert attempts == 3
        async with db.connection() as conn:
            records = await rows(
                conn, "select detail from audit_log where action='channel.update_skipped'"
            )
        assert len(records) == (1 if error is ValueError else 0)
        if records:
            assert records[0]["detail"]["update_id"] == 501
            assert records[0]["detail"]["error_class"] == "ValueError"
    finally:
        await service.close()


async def test_full_window_warns_once_until_offset_can_advance(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    stamp = 0.0
    service.clock = lambda: stamp
    channel_env.retry_after = 0
    channel_env.updates[:] = [telegram("held", 501), telegram("other", 502, 456)]
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call = adapter.call
    failures = 0

    async def fail_head(method: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        nonlocal failures
        if method == "sendMessage" and data and data["chat_id"] == "123" and failures < 3:
            failures += 1
            channel_env.faults["sendMessage"] = [429]
        return await call(method, data, **kwargs)

    monkeypatch.setattr(adapter, "call", fail_head)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal stamp
        assert data["limit"] == 100
        stamp = float((count - 1) * 11) if count <= 2 else 400.0 + count
        if count == 2:
            # The 101st update cannot enter the full, unacknowledged window.
            channel_env.updates.extend(telegram("other", i, 456) for i in range(503, 602))
        if count in {3, 4, 5}:
            assert sum(m.get("chat_id") == "456" for m in channel_env.messages) == 99
        if count == 6:
            assert sum(m.get("chat_id") == "456" for m in channel_env.messages) == 100
        assert data.get("offset") == (602 if count == 6 else 601 if count == 5 else None)
        return count == 6

    caplog.set_level(logging.WARNING, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        stalls = [r for r in caplog.records if "window_stalled:501" in r.getMessage()]
        assert len(stalls) == 1
        assert stalls[0].levelno == logging.WARNING
        assert "held for 11.0s" in stalls[0].getMessage()
    finally:
        await service.close()


async def test_stop_interrupts_the_single_pass_wait(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 60
    channel_env.retry_after = 120
    channel_env.faults["sendMessage"] = [429, 429]
    channel_env.updates[:] = [telegram("held", 501), telegram("other", 502, 456)]
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call = adapter.call
    pass_finished = asyncio.Event()
    stop = asyncio.Event()

    async def observe(method: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        try:
            return await call(method, data, **kwargs)
        finally:
            if method == "sendMessage" and data and data["chat_id"] == "456":
                pass_finished.set()

    monkeypatch.setattr(adapter, "call", observe)
    task = asyncio.create_task(poll(service, "tg", adapter, stop))
    try:
        await asyncio.wait_for(pass_finished.wait(), 5)
        # Let the completed submit return and the poller enter its interruptible wait.
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 1)
        assert sum(path.endswith("getUpdates") for path, _, _ in channel_env.requests) == 1
    finally:
        stop.set()
        await task
        await service.close()


@pytest.mark.parametrize(
    "outcome", ["question", "pair", "use", "unpaired", "decline", "notice", "committed_notice"]
)
async def test_restart_replays_receipts_and_ephemeral_outcomes(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from datetime import timedelta

    from glm.db.session import SafeConnection

    text = "question"
    async with db.connection() as conn, transaction(conn):
        if outcome == "pair":
            code = await store.pair_code(conn, "tg", "writer")
            text = f"/pair {code.code}"
        elif outcome != "unpaired":
            binding = await store.bind(conn, "tg", "telegram", "456")
            if outcome == "use":
                text = "/use test"
            if outcome == "decline":
                await store.deselect(
                    conn, "tg", "456", before_or_at=binding.selected_at + timedelta(seconds=1)
                )
    channel_env.updates[:] = [telegram("held", 501), telegram(text, 502, 456)]
    accept = store.accept
    commit = SafeConnection.commit
    lost_ack = False

    async def rollback(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await accept(*args, **kwargs)
        raise ConnectionError("injected failure before commit")

    async def commit_without_ack(conn: SafeConnection) -> None:
        nonlocal lost_ack
        await commit(conn)
        if not lost_ack:
            lost_ack = True
            raise ConnectionError("injected lost commit acknowledgement")

    if outcome == "notice":
        monkeypatch.setattr(store, "accept", rollback)
    if outcome == "committed_notice":
        monkeypatch.setattr(SafeConnection, "commit", commit_without_ack)
    results: list[dict[str, Any]] = []
    snapshots: list[list[dict[str, Any]]] = []

    async def replay() -> None:
        # Fresh Runtime AND fresh poll task: no done IDs, result cache, routes or unknown keys.
        service = Runtime(db.registry)
        service.settings.channel_poll_backoff = 0.01
        adapter = service.adapter("tg")
        receive = adapter.receive
        submit = service.receive

        def held(update: dict[str, Any]) -> list[Inbound]:
            if update["update_id"] == 501:
                raise NotebookUnavailableError("injected held head")
            return receive(update)

        async def record(account: str, event: Inbound) -> dict[str, Any]:
            result = await submit(account, event)
            results.append(result)
            return result

        async def inspect(count: int, data: dict[str, Any]) -> bool:
            assert data.get("offset") is None
            return count == 2

        with monkeypatch.context() as patch:
            patch.setattr(adapter, "receive", held)
            patch.setattr(service, "receive", record)
            try:
                await drive(service, patch, inspect)
                async with db.connection() as conn:
                    snapshots.append(await rows(conn, "select id,kind from jobs order by id"))
            finally:
                await service.close()

    await replay()
    await replay()
    assert len(results) == 2
    if outcome in {"question", "pair", "use"}:
        assert results[0]["id"] == results[1]["id"]
        assert results[0]["state"] == ("queued" if outcome == "question" else "completed")
        assert snapshots[0] == snapshots[1]
        assert not channel_env.messages  # Command replies are queued once for delivery.
    elif outcome == "committed_notice":
        assert [r["state"] for r in results] == ["unconfirmed", "queued"]
        assert len(channel_env.messages) == 1
        assert snapshots[0] == snapshots[1]
    else:
        expected = {"unpaired": "unpaired", "decline": "unavailable", "notice": "unconfirmed"}[
            outcome
        ]
        assert [r["state"] for r in results] == [expected, expected]
        assert len(channel_env.messages) == 2
        assert channel_env.messages[0]["text"] == channel_env.messages[1]["text"]
        assert snapshots[0] == snapshots[1]
        assert all(row["kind"] == "channel.deselect" for row in snapshots[0])


async def test_unreadable_chats_are_independent_and_audits_must_commit(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.updates[:] = [
        {"update_id": 501, "message": {"message_id": 501, "chat": {}}},
        {"update_id": 502, "message": {"message_id": 502, "chat": {}}},
        telegram("other", 503, 456),
    ]
    audit = service.audit_skipped_update
    failed = False

    async def audit_after_recovery(
        account: str, update_id: int | str, error: str
    ) -> dict[str, Any]:
        nonlocal failed
        if update_id == 501 and not failed:
            failed = True
            raise NotebookUnavailableError("injected audit outage")
        return await audit(account, update_id, error)

    monkeypatch.setattr(service, "audit_skipped_update", audit_after_recovery)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count > 1:
            async with db.connection() as conn:
                records = await rows(
                    conn,
                    "select target_id from audit_log where action='channel.update_skipped' "
                    "order by target_id",
                )
            assert [row["target_id"] for row in records] == (
                ["502"] if count == 2 else ["501", "502"]
            )
            assert len(channel_env.messages) == 1
        assert data.get("offset") == (504 if count == 3 else None)
        return count == 3

    try:
        await drive(service, monkeypatch, inspect)
    finally:
        await service.close()


async def test_third_attempt_waits_for_audit_without_processing_again(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.updates[:] = [telegram("poison", 501), telegram("later", 502)]
    adapter = service.adapter("tg")
    receive = adapter.receive
    audit = service.audit_skipped_update
    tries = 0
    audits = 0

    def fail(update: dict[str, Any]) -> list[Inbound]:
        nonlocal tries
        if update["update_id"] == 501:
            tries += 1
            raise ValueError("injected malformed update")
        return receive(update)

    async def audit_after_recovery(
        account: str, update_id: int | str, error: str
    ) -> dict[str, Any]:
        nonlocal audits
        audits += 1
        if audits == 1:
            raise NotebookUnavailableError("injected audit outage")
        return await audit(account, update_id, error)

    monkeypatch.setattr(adapter, "receive", fail)
    monkeypatch.setattr(service, "audit_skipped_update", audit_after_recovery)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count < 5:
            assert not channel_env.messages
        assert data.get("offset") == (503 if count == 5 else None)
        return count == 5

    try:
        await drive(service, monkeypatch, inspect)
        assert tries == 3 and audits == 2
        assert len(channel_env.messages) == 1
        async with db.connection() as conn:
            records = await rows(
                conn, "select detail from audit_log where action='channel.update_skipped'"
            )
        assert len(records) == 1 and records[0]["detail"]["error_class"] == "ValueError"
    finally:
        await service.close()
