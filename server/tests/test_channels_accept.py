"""Acceptance regressions adapted from the w4 review; real Oracle and localhost peers."""

# ruff: noqa: F811
import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from channels_support import Platforms
from conftest import Sandbox
from test_channels import (  # noqa: F401
    _create_extra_notebooks,
    _drop_extra_users,
    channel_env,
    notebook_outage,
)

from glm.api.app import create_app
from glm.api.sse import Event
from glm.channels.service import runtime
from glm.channels.types import Binding, DeliveryError, Inbound, Language, NotebookUnavailableError
from glm.db.session import SafeConnection
from glm.db.sql import Connection, execute, transaction
from glm.store import channels as store


@pytest.mark.parametrize("warm", [True, False])
async def test_commit_ack_loss_is_unconfirmed(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, warm: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        binding = await store.bind(conn, "tg", "telegram", "123", role="writer")
    if warm:
        service._cache_route("tg", "123", "test", binding)
    commit = SafeConnection.commit
    injected = False

    async def lost_ack(conn: SafeConnection) -> None:
        nonlocal injected
        await commit(conn)
        if not injected:
            injected = True
            raise ConnectionError("Database committed; acknowledgement lost")

    monkeypatch.setattr(SafeConnection, "commit", lost_ack)
    event = Inbound(id="lost-commit-ack", chat="123", text="question")
    try:
        result = await service.submit("tg", event)
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", event)
        assert receipt and receipt["state"] == "queued" and receipt["job_id"]
        assert result["state"] == "unconfirmed"
        assert "send it again" in result["response"]["parts"][0]
        # Consuming the acknowledgement must not turn a replay into a decline.
        replay = await service.submit("tg", event)
        assert replay["state"] == "unconfirmed"
        service._unreachable.clear()
        recovered = await service.submit("tg", event)
        assert recovered["id"] == receipt["id"]
        assert all("was not accepted" not in m.get("text", "") for m in channel_env.messages)
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("stale_unknown", [False, True])
async def test_invalid_pair_preserves_existing_binding(
    db: Sandbox, channel_env: Platforms, stale_unknown: bool
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
    if stale_unknown:
        service.unknown[("tg", "123")] = service.clock()
    try:
        await service.submit("tg", Inbound(id="bad-pair", chat="123", text="/pair typo"))
        event = Inbound(id="after-bad-pair", chat="123", text="question")
        result = await service.submit("tg", event)
        async with db.connection() as conn:
            binding = await store.bindings(conn, "tg", "123")
            receipt = await store.receipt(conn, "tg", event)
        assert binding and binding[0].id == target.id
        assert result["state"] == "queued" and receipt is not None
        assert ("tg", "123") not in service.unknown
    finally:
        await service.close()


async def test_unconfirmed_webhook_has_an_outcome(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "hook", "webhook", "123", role="writer")
    commit = SafeConnection.commit

    async def lost_ack(conn: SafeConnection) -> None:
        await commit(conn)
        raise ConnectionError("Database committed; acknowledgement lost")

    monkeypatch.setattr(SafeConnection, "commit", lost_ack)
    event = Inbound(id="unknown-hook", chat="123", text="question")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            for mode in ("wait", "nowait", "sse"):
                headers = {"Authorization": "Bearer test-secret-value-12345"}
                if mode == "sse":
                    headers["Accept"] = "text/event-stream"
                response = await client.post(
                    "/channels/webhook/hook" + ("?wait=false" if mode == "nowait" else ""),
                    json=event.model_dump(),
                    headers=headers,
                )
                assert response.status_code == (202 if mode == "nowait" else 200)
                assert '"unconfirmed"' in response.text
                assert not service._accepted_ingress
        async with db.connection() as conn:
            assert await store.receipt(conn, "hook", event)
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()


async def test_failed_commit_without_receipt_can_recover(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
    service._cache_route("tg", "123", "test", target)
    commit = SafeConnection.commit

    async def failed_commit(conn: SafeConnection) -> None:
        raise ConnectionError("Commit did not reach Oracle")

    monkeypatch.setattr(SafeConnection, "commit", failed_commit)
    event = Inbound(id="rolled-back", chat="123", text="question")
    try:
        assert (await service.submit("tg", event))["state"] == "unconfirmed"
        async with db.connection() as conn:
            assert await store.receipt(conn, "tg", event) is None
        assert (await service.submit("tg", event))["state"] == "unconfirmed"
        monkeypatch.setattr(SafeConnection, "commit", commit)
        service._unreachable.clear()
        assert (await service.submit("tg", event))["state"] == "queued"
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()


@pytest.mark.parametrize("command", ["pair", "use", "stop", "new", "immediate"])
async def test_command_commit_ack_loss_is_unconfirmed(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123", role="writer")
        code = await store.pair_code(conn, "tg", "writer")
    text = {
        "pair": "/pair " + code.code,
        "use": "/use test",
        "stop": "/stop",
        "new": "/new",
        "immediate": "/use missing",
    }[command]
    commit = SafeConnection.commit

    async def lost_ack(conn: SafeConnection) -> None:
        await commit(conn)
        raise ConnectionError("Database committed; acknowledgement lost")

    monkeypatch.setattr(SafeConnection, "commit", lost_ack)
    event = Inbound(id="unknown-command", chat="123", text=text)
    try:
        assert (await service.submit("tg", event))["state"] == "unconfirmed"
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", event)
        assert receipt and receipt["state"] == "completed"
        assert (await service.submit("tg", event))["state"] == "unconfirmed"
        monkeypatch.setattr(SafeConnection, "commit", commit)
        service._unreachable.clear()
        assert (await service.submit("tg", event))["id"] == receipt["id"]
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()


async def test_shutdown_during_commit_preserves_unknown_outcome(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.05
    service.settings.channel_shutdown_timeout = 0.15
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
    service._cache_route("tg", "123", "test", target)
    commit = SafeConnection.commit
    committed = asyncio.Event()

    async def held_ack(conn: SafeConnection) -> None:
        await commit(conn)
        committed.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(SafeConnection, "commit", held_ack)
    event = Inbound(id="shutdown-commit", chat="123", text="question")
    try:
        with pytest.raises(NotebookUnavailableError):
            await service.submit("tg", event, wait=False)
        await asyncio.wait_for(committed.wait(), 10)
        await service.close()
        monkeypatch.setattr(SafeConnection, "commit", commit)
        service._mark_unreachable("test")
        assert (await service.submit("tg", event))["state"] == "unconfirmed"
        service._unreachable.clear()
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", event)
        assert receipt and (await service.submit("tg", event))["id"] == receipt["id"]
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()


@pytest.mark.parametrize("shutdown", [True, False])
async def test_drip_outbound_and_shutdown_are_bounded(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    release, started = asyncio.Event(), asyncio.Event()
    peers: set[asyncio.Task[None]] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            )
            started.set()
            while not release.is_set():
                writer.write(b"1\r\n \r\n")
                await writer.drain()
                await asyncio.sleep(0.02)
            writer.write(b"2\r\n{}\r\n0\r\n\r\n")
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(serve(reader, writer))
        peers.add(task)
        task.add_done_callback(peers.discard)

    server = await asyncio.start_server(connect, "127.0.0.1", 0)
    config = tmp_path / "channels.toml"
    config.write_text(
        '[accounts.hook]\nchannel="webhook"\nsecret="test-secret-value-12345"\n'
        f'outbound_url="http://127.0.0.1:{server.sockets[0].getsockname()[1]}/outbound"\n'
    )
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
    monkeypatch.setenv("GLM_CHANNEL_HTTP_TIMEOUT", "0.1")
    monkeypatch.setenv("GLM_CHANNEL_OUTBOUND_TIMEOUT", "0.2")
    monkeypatch.setenv("GLM_CHANNEL_SHUTDOWN_TIMEOUT", "0.3")
    service = runtime(raw_db.registry)
    service.settings.channel_lookup_timeout = 0.05
    service.unknown[("hook", "123")] = service.clock()
    closer = None
    sender = None
    try:
        if not shutdown:
            sender = asyncio.create_task(
                service.adapter("hook").send(
                    Inbound(id="drip", chat="123"), "test", suggestions=[], key="drip"
                )
            )
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.sleep(0.6)
            assert sender.done(), "Drip response exceeded the total outbound deadline"
            with pytest.raises(DeliveryError) as error:
                await sender
            assert not error.value.permanent
            return
        with pytest.raises(NotebookUnavailableError):
            await service.submit_batch("hook", [Inbound(id="drip", chat="123")], wait=False)
        await asyncio.wait_for(started.wait(), 2)
        closer = asyncio.create_task(service.close())
        await asyncio.sleep(0.6)
        assert closer.done(), "Shutdown waited past its total deadline on a drip response"
        await closer
        assert not service._ingress and not service._background_tasks
    finally:
        release.set()
        if closer is not None:
            await asyncio.wait_for(closer, 3)
        if sender is not None:
            await asyncio.gather(sender, return_exceptions=True)
        await service.close()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*peers, return_exceptions=True)


@pytest.mark.parametrize("cancel_close", [False, True])
async def test_shutdown_cancels_stalled_tasks_and_closes_clients(
    raw_db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, cancel_close: bool
) -> None:
    from glm.channels.adapters import _http

    service = runtime(raw_db.registry)
    service.settings.channel_shutdown_timeout = 0.15
    service.adapter("tg")
    closed = asyncio.Event()
    close_all = _http.close_all

    async def observed_close() -> None:
        await close_all()
        closed.set()

    monkeypatch.setattr(_http, "close_all", observed_close)
    stalled = asyncio.create_task(asyncio.Event().wait())
    service._background_tasks.add(stalled)
    stalled.add_done_callback(service._background_tasks.discard)
    attempt = asyncio.create_task(asyncio.Event().wait())
    service._ingress[("tg", "123", "stalled")] = attempt  # type: ignore[assignment]
    attempt.add_done_callback(lambda _: service._ingress.pop(("tg", "123", "stalled"), None))
    closer = asyncio.create_task(service.close())
    await asyncio.sleep(0)
    if cancel_close:
        closer.cancel()
    done, _ = await asyncio.wait([closer], timeout=0.5)
    try:
        assert done, "Shutdown did not cancel stalled work within its total deadline"
        with suppress(asyncio.CancelledError):
            await closer
        assert stalled.cancelled() and attempt.cancelled()
        assert closed.is_set() and not service._adapters
    finally:
        attempt.cancel()
        stalled.cancel()
        closer.cancel()
        await asyncio.gather(attempt, stalled, closer, return_exceptions=True)
        await service.close()


async def test_pending_notice_tasks_are_capped(
    raw_db: Sandbox, channel_env: Platforms, caplog: pytest.LogCaptureFixture
) -> None:
    service = runtime(raw_db.registry)
    # Schedule in one turn so the localhost sends remain pending at the cap.
    for i in range(140):
        service._notice_pending("tg", Inbound(id=str(i), chat="123"), "en")
    try:
        assert len(service._background_tasks) == 128
        assert "background task limit" in caplog.text
    finally:
        await service.close()


async def test_poll_reply_retry_after_delays_redelivery(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from channels_support import telegram

    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll

    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.retry_after = 1
    channel_env.faults["sendMessage"] = [429]
    channel_env.updates.append(telegram("question", 501))
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    call = adapter.call
    times: list[float] = []
    stop = asyncio.Event()

    async def timed_call(method: str, *args: Any, **kwargs: Any) -> Any:
        result = await call(method, *args, **kwargs)
        if method == "sendMessage":
            stop.set()
        return result

    # Timestamp both the failed send and the successful retry against the real peer.
    async def observe(method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "sendMessage":
            times.append(asyncio.get_running_loop().time())
        return await timed_call(method, *args, **kwargs)

    monkeypatch.setattr(adapter, "call", observe)
    try:
        async with asyncio.timeout(30):
            await poll(service, "tg", adapter, stop)
        assert len(times) == 2
        assert times[1] - times[0] >= channel_env.retry_after
        assert [
            p.get("offset") for path, p, _ in channel_env.requests if path.endswith("getUpdates")
        ] == [None, None]
    finally:
        stop.set()
        await service.close()


@pytest.mark.parametrize("pair", [False, True])
async def test_transient_decline_send_leaves_http_to_redelivery(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, pair: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    connection = db.registry.connection
    async with connection("test") as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123", role="writer")
        code = await store.pair_code(conn, "tg", "writer")

    try:
        async with notebook_outage(db, "test"):
            channel_env.faults["sendMessage"] = [503]
            from channels_support import telegram

            payload = telegram("/pair " + code.code if pair else "question", 501)
            event = service.adapter("tg").receive(payload)[0]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client:
                response = await client.post(
                    "/channels/telegram/tg",
                    json=payload,
                    headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
                )
                assert response.status_code == 503, response.text
                response = await client.post(
                    "/channels/telegram/tg",
                    json=payload,
                    headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
                )
                assert response.status_code == 200, response.text
        # The registry file points at the closed port until the outage ends.
        async with connection("test") as conn:
            assert await store.receipt(conn, "tg", event) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize(
    "account,language", [("line", "en"), ("discord", "en"), ("discord", "zh-Hant")]
)
async def test_pair_decline_uses_fallback_language(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
    language: Language,
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    connection = db.registry.connection
    async with connection("test") as conn, transaction(conn):
        code = await store.pair_code(conn, account, "writer")

    try:
        async with notebook_outage(db, "test"):
            result = await service.submit(
                account,
                Inbound(
                    id="pair-language", chat="789", text="/pair " + code.code, language=language
                ),
            )
        text = result["response"]["parts"][0]
        assert result["state"] == "unavailable"
        assert "目前有筆記本" in text
        assert ("Could not check" in text) == (language != "zh-Hant")
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_hanging_partial_outage_pending_then_decline(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    connection = db.registry.connection
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.2
    service.settings.channel_database_timeout = 0.8
    async with connection("test") as conn, transaction(conn):
        await store.bind(conn, "tg", "telegram", "123", role="writer")

    try:
        # test accepts the TCP connection and sends nothing. other answers, so the
        # question is declined after the database budget, not held.
        async with notebook_outage(db, "test", silent=True):
            event = Inbound(id="hang-poll", chat="123", text="question")
            result = await service.submit("tg", event)
            await service.close()
            text = json.dumps(channel_env.messages)
            assert result["state"] == "unavailable"
            assert "channel will retry" not in text and "was not accepted" in text
            assert "few minutes" in text
            service._unreachable.clear()
            service._unavailable_chats.clear()
            event = event.model_copy(update={"id": "hang-http"})
            # A real answer from other extends HTTP waiting for this no-write decline.
            result = await service.submit("tg", event, wait=False)
            assert result["state"] == "unavailable"
            await service.close()
            assert not service._ingress and not service._ingress_deferred
            assert service._retry_ingress.get() is None
        async with connection("test") as conn:
            assert await store.receipt(conn, "tg", Inbound(id="hang-poll", chat="123")) is None
            assert await store.receipt(conn, "tg", Inbound(id="hang-http", chat="123")) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_line_batch_retains_decline_until_whole_delivery_succeeds(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.15
    connection = db.registry.connection
    async with connection("test") as conn, transaction(conn):
        await store.bind(conn, "line", "line", "123", role="writer")
    async with connection("other") as conn, transaction(conn):
        target = await store.bind(conn, "line", "line", "456", role="writer")
        await execute(
            conn,
            "update channel_bindings set selected_at=systimestamp-interval '25' hour where id=:id",
            {"id": target.id},
        )
    release = asyncio.Event()
    accept = store.accept

    async def slow_accept(
        conn: Connection, binding: Binding, event: Inbound, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        result = await accept(conn, binding, event, *args, **kwargs)
        if event.id == "slow-event":
            await release.wait()
        return result

    try:
        # test refuses connections. Chat 456's selection is 25 hours old, so that event
        # is accepted on other while chat 123 is declined.
        async with notebook_outage(db, "test"):
            await service.receive("line", Inbound(id="prior-event", chat="123", text="prior"))
            service._cache_route("line", "456", "other", target)
            channel_env.messages.clear()
            monkeypatch.setattr(store, "accept", slow_accept)
            events = [
                {
                    "type": "message",
                    "source": {"userId": chat},
                    "message": {"type": "text", "id": identity, "text": "question"},
                }
                for chat, identity in [("123", "declined-event"), ("456", "slow-event")]
            ]
            raw = json.dumps({"events": events}).encode()
            headers = {
                "X-Line-Signature": base64.b64encode(
                    hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
                ).decode()
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client:
                first = await client.post("/channels/line/line", content=raw, headers=headers)
                assert first.status_code == 503, first.text
                declined = [m for m in channel_env.messages if m.get("to") == "123"]
                assert len(declined) == 1 and "was not accepted" in json.dumps(declined)
                key = ("line", "123", "declined-event")
                assert key in service._accepted_ingress
                again = await client.post("/channels/line/line", content=raw, headers=headers)
                assert again.status_code == 503, again.text
                assert key in service._accepted_ingress
                assert len([m for m in channel_env.messages if m.get("to") == "123"]) == 1
                release.set()
                await service.close()
        service._unreachable.clear()
        service._unavailable_chats.clear()
        db.registry.invalidate("test")
        service.settings.channel_lookup_timeout = 2
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            second = await client.post("/channels/line/line", content=raw, headers=headers)
            assert second.status_code == 200, second.text
            assert second.json()["items"][0]["state"] == "unavailable"
        async with connection("test") as conn:
            receipt = await store.receipt(conn, "line", Inbound(id="declined-event", chat="123"))
            assert receipt is None
    finally:
        release.set()
        await service.close()
        await _drop_extra_users(db, users)


async def test_cancelled_submit_and_close_cleanup(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 2

    try:
        # The binding is not selected. test then accepts TCP and sends nothing, so the
        # submit can be cancelled while the lookup is still in registry.connection.
        async with db.connection() as conn, transaction(conn):
            binding = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await store.deselect(
                conn,
                "tg",
                "123",
                before_or_at=binding.selected_at + timedelta(seconds=1),
            )
        async with notebook_outage(db, "test", silent=True) as down:
            event = Inbound(id="cancelled-http", chat="123", text="question")
            caller = asyncio.create_task(service.submit("tg", event, wait=False))
            await asyncio.wait_for(down.accepted.wait(), 10)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert service._ingress
            await down.refuse()
            await service.close()
            assert not service._ingress and not service._ingress_deferred
            assert service._retry_ingress.get() is None
            assert ("tg", "123", "cancelled-http") in service._accepted_ingress
            assert "was not accepted" in json.dumps(channel_env.messages)
            await service.submit("tg", event, wait=False)
            assert sum("was not accepted" in m.get("text", "") for m in channel_env.messages) == 1
            assert not service._accepted_ingress
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_partial_cache_masks_total_outage(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)

    try:
        # test refuses. other answers and neither chat is bound, so the message is declined.
        async with notebook_outage(db, "test"):
            first = await service.submit("tg", Inbound(id="partial", chat="123", text="question"))
            assert first["state"] == "unavailable"
            # Both notebooks refuse. Nobody answered, so the message is held and other
            # is not marked unreachable.
            async with notebook_outage(db, "other"):
                with pytest.raises(NotebookUnavailableError):
                    await service.submit(
                        "tg", Inbound(id="all-down-fresh", chat="fresh", text="question")
                    )
                with pytest.raises(NotebookUnavailableError):
                    await service.submit(
                        "tg", Inbound(id="all-down-cached", chat="123", text="question")
                    )
                assert "other" not in service._unreachable
            db.registry.invalidate("other")

            async def no_probe(slug: str) -> bool:
                pytest.fail(f"reachability probe of {slug} after invalidate")

            monkeypatch.setattr(service, "_can_reach", no_probe)
            result = await service.submit(
                "tg", Inbound(id="new-generation", chat="123", text="question")
            )
            assert result["state"] == "unavailable"
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("scenario", ["partial", "total", "invalid_pair", "unpaired"])
async def test_discord_slash_reply_shown_once(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from types import SimpleNamespace

    import discord
    from discord import app_commands

    from glm.channels.adapters.discord import Discord
    from glm.channels.runner import discord_gateway

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    connection = db.registry.connection
    commands = {}
    followups = []
    stop = asyncio.Event()

    @asynccontextmanager
    async def stopped(slug: str) -> AsyncIterator[Connection]:
        if scenario == "total" or scenario == "partial" and slug == "test":
            raise ConnectionError("injected stopped notebook")
        async with connection(slug) as conn:
            yield conn

    async def defer(**kwargs: Any) -> None:
        assert kwargs == {"ephemeral": True}

    async def followup(text: str, **kwargs: Any) -> None:
        assert kwargs == {"ephemeral": True}
        followups.append(text)

    async def start(client: Any, token: str) -> None:
        interaction = SimpleNamespace(
            id=801,
            channel_id=123,
            user=SimpleNamespace(id=42),
            guild_id=None,
            locale="en-US",
            response=SimpleNamespace(defer=defer),
            followup=SimpleNamespace(send=followup),
        )
        cmd = "pair" if scenario == "invalid_pair" else "status"
        await commands[cmd].callback(interaction, "bad-code" if cmd == "pair" else "")
        stop.set()

    def add_command(tree: Any, cmd: Any) -> None:
        commands[cmd.name] = cmd

    try:
        monkeypatch.setattr(db.registry, "connection", stopped)
        monkeypatch.setattr(discord.Client, "start", start)
        monkeypatch.setattr(app_commands.CommandTree, "add_command", add_command)
        adapter = service.adapter("discord")
        assert isinstance(adapter, Discord)
        await discord_gateway(service, "discord", adapter, stop)
        assert len(followups) == 1
        assert not channel_env.messages, "Slash replies belong in the ephemeral followup only"
    finally:
        await service.close()
        await _drop_extra_users(db, users)


async def test_decline_in_flight_has_no_pending_notice(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.05
    entered, release = asyncio.Event(), asyncio.Event()
    adapter = service.adapter("tg")
    send = adapter.send

    async def slow_decline(event: Inbound, text: str, **kwargs: Any) -> str:
        if kwargs["key"].startswith("unavailable:"):
            entered.set()
            await release.wait()
        return await send(event, text, **kwargs)

    try:
        async with db.connection() as conn, transaction(conn):
            binding = await store.bind(conn, "tg", "telegram", "123", role="writer")
            await store.deselect(
                conn,
                "tg",
                "123",
                before_or_at=binding.selected_at + timedelta(seconds=1),
            )
        # test refuses connections, so the question is declined and the send is the gate.
        async with notebook_outage(db, "test"):
            await service.receive("tg", Inbound(id="prime", chat="123", text="question"))
            channel_env.messages.clear()
            monkeypatch.setattr(adapter, "send", slow_decline)
            event = Inbound(id="late-decline", chat="123", text="question")
            with pytest.raises(NotebookUnavailableError):
                await service.submit("tg", event, wait=False)
            assert entered.is_set()
            assert not service._ingress_notices
            release.set()
            await service.close()
            assert len(channel_env.messages) == 1
            assert "was not accepted" in channel_env.messages[0]["text"]
            result = await service.submit("tg", event, wait=False)
            assert result["state"] == "unavailable"
            assert len(channel_env.messages) == 1
            assert not service._accepted_ingress
    finally:
        release.set()
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("permanent", [False, True])
async def test_poll_decline_failure_retains_offset_or_logs_permanent(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    permanent: bool,
) -> None:
    from channels_support import telegram

    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll

    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    connection = db.registry.connection
    stop = asyncio.Event()
    runner = None

    try:
        channel_env.retry_after = 0  # This case exercises offset retention; pacing is tested above.
        channel_env.updates.append(telegram("question", 501))
        adapter = service.adapter("tg")
        assert isinstance(adapter, Telegram)
        event = adapter.receive(channel_env.updates[0])[0]
        async with notebook_outage(db, "test"):
            channel_env.faults["sendMessage"] = [403] if permanent else [503] * 4
            runner = asyncio.create_task(poll(service, "tg", adapter, stop))
            async with asyncio.timeout(30):
                while not any(  # noqa: ASYNC110 - observe the local peer's acknowledgement
                    path.endswith("getUpdates") and payload.get("offset") == 502
                    for path, payload, _ in channel_env.requests
                ):
                    await asyncio.sleep(0.01)
            stop.set()
            await runner
            polls = [
                payload.get("offset")
                for path, payload, _ in channel_env.requests
                if path.endswith("getUpdates")
            ]
            if permanent:
                assert "Permanent channel reply failure" in caplog.text
                assert not channel_env.messages
            else:
                assert polls[:5] == [None] * 5
                assert len(channel_env.messages) == 1
        async with connection("test") as conn:
            assert await store.receipt(conn, "tg", event) is None
    finally:
        stop.set()
        if runner is not None:
            await runner
        await service.close()
        await _drop_extra_users(db, users)


async def test_http_cancellation_after_command_reply_retains_outcome(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.api.routers import channel_ingress

    service = runtime(db.registry)
    entered, release = asyncio.Event(), asyncio.Event()
    updates = channel_ingress.updates

    async def delayed_updates(*args: Any) -> AsyncIterator[Event]:
        entered.set()
        await release.wait()
        async for item in updates(*args):
            yield item

    monkeypatch.setattr(channel_ingress, "updates", delayed_updates)
    event = Inbound(id="cancel-after-reply", chat="123", text="/pair invalid")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            caller = asyncio.create_task(
                client.post(
                    "/channels/webhook/hook",
                    json=event.model_dump(),
                    headers={"Authorization": "Bearer test-secret-value-12345"},
                )
            )
            await asyncio.wait_for(entered.wait(), 30)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert ("hook", "123", event.id) in service._accepted_ingress
            before = len(channel_env.messages)
            release.set()
            response = await client.post(
                "/channels/webhook/hook",
                json=event.model_dump(),
                headers={"Authorization": "Bearer test-secret-value-12345"},
            )
            assert response.status_code == 200
            assert len(channel_env.messages) == before
            assert not service._accepted_ingress
    finally:
        release.set()
        await service.close()


async def test_capacity_rejection_keeps_poll_offset_and_http_retry(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from channels_support import telegram

    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll

    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.02
    service.settings.channel_poll_backoff = 0.01
    gate = asyncio.Event()
    receive = service.receive
    stop = asyncio.Event()
    runner = None

    async def held_receive(*args: Any) -> dict[str, Any]:
        await gate.wait()
        return await receive(*args)

    monkeypatch.setattr(service, "receive", held_receive)
    try:
        with pytest.raises(NotebookUnavailableError):
            await service.submit_batch(
                "tg", [Inbound(id=str(i), chat="held") for i in range(128)], wait=False
            )
        assert len(service._ingress) == 128
        payload = telegram("capacity", 501)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            result = await client.post(
                "/channels/telegram/tg",
                json=payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
            )
            assert result.status_code == 503
        channel_env.updates.append(payload)
        adapter = service.adapter("tg")
        assert isinstance(adapter, Telegram)
        runner = asyncio.create_task(poll(service, "tg", adapter, stop))
        async with asyncio.timeout(30):
            while sum(path.endswith("getUpdates") for path, _, _ in channel_env.requests) < 3:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        stop.set()
        await runner
        assert all(
            "offset" not in body
            for path, body, _ in channel_env.requests
            if path.endswith("getUpdates")
        )
    finally:
        stop.set()
        if runner is not None:
            await runner
        for task in list(service._ingress.values()):
            task.cancel()
        await service.close()
        assert not service._ingress and not service._ingress_deferred


async def test_cached_outcomes_expire_and_evict(db: Sandbox, channel_env: Platforms) -> None:
    service = runtime(db.registry)
    # No binding: each accepted platform reply is a real outcome without a DB receipt.
    first = Inbound(id="oldest", chat="123", text="question")
    await service.submit_batch("tg", [first], acknowledge=False)
    for i in range(128):
        await service.submit_batch("tg", [Inbound(id=str(i), chat="123")], acknowledge=False)
    assert len(service._accepted_ingress) == 128
    before = len(channel_env.messages)
    await service.submit("tg", first)  # Eviction permits a fresh reply.
    assert len(channel_env.messages) == before + 1
    stamp = service.clock()
    service.clock = lambda: stamp + 301
    before = len(channel_env.messages)
    await service.submit(
        "tg", Inbound(id="127", chat="123")
    )  # Expiry also permits fresh processing.
    assert len(channel_env.messages) == before + 1
    assert not service._accepted_ingress
    await service.close()
