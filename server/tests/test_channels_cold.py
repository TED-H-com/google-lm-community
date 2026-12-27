"""Cold-notebook measurements and ingress regressions, using real Oracle receipts."""

# Imported pytest fixture is intentionally shadowed by test arguments.
# ruff: noqa: F811

import asyncio
import base64
import hashlib
import hmac
import json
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
from glm.channels.runner import discord_receive, poll
from glm.channels.service import Runtime, runtime
from glm.channels.types import Inbound, NotebookUnavailableError
from glm.db.sql import one, transaction
from glm.store import channels as store


@pytest.mark.parametrize("path", ["poll", "telegram", "line", "discord", "webhook"])
@pytest.mark.parametrize("stopped", [False, True])
async def test_ingress_outage_and_recovery(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    stopped: bool,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.05
    service.settings.channel_poll_backoff = 0.01
    account = {"poll": "tg", "telegram": "tg", "webhook": "hook"}.get(path, path)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(
            conn,
            account,
            service.account(account).channel,
            "123",
            role="writer",
            language="zh-Hant",
        )
    if path != "line":
        service._cache_route(account, "123", "test", target)
    connection = db.registry.connection
    gate = asyncio.Event()

    @asynccontextmanager
    async def delayed(slug):
        if stopped and not gate.is_set():
            raise ConnectionError("injected stopped database")
        await gate.wait()
        async with connection(slug) as conn:
            yield conn

    event = Inbound(id="outage", chat="123", text="資料在哪裡？", language="zh-Hant")
    if path == "discord":
        # Ordinary gateway messages do not include a locale. Keep the bound chat's
        # Traditional Chinese preference even when the adapter defaults to English.
        event = event.model_copy(update={"language": "en"})
    monkeypatch.setattr(db.registry, "connection", delayed)
    stop = asyncio.Event()
    runner: asyncio.Task[Any] | None = None
    try:
        if path == "poll":
            adapter = service.adapter(account)
            assert isinstance(adapter, Telegram)
            channel_env.updates.append(telegram(event.text, 101))
            event = adapter.receive(channel_env.updates[0])[0]
            runner = asyncio.create_task(poll(service, account, adapter, stop))
        elif path == "discord":
            runner = asyncio.create_task(discord_receive(service, account, event))
        else:
            payload = event.model_dump(mode="json")
            headers = {"Authorization": "Bearer test-secret-value-12345"}
            if path == "telegram":
                payload = telegram(event.text, 101)
                headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"}
            elif path == "line":
                payload = {
                    "events": [
                        {
                            "type": "message",
                            "source": {"userId": "123"},
                            "replyToken": "one-shot",
                            "message": {"type": "text", "id": event.id, "text": event.text},
                        }
                    ]
                }
            raw = json.dumps(payload).encode()
            if path == "line":
                headers = {
                    "X-Line-Signature": base64.b64encode(
                        hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
                    ).decode()
                }
            event = service.adapter(account).receive(payload)[0]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client:
                for _ in range(2):
                    response = await client.post(
                        f"/channels/{path}/{account}?wait=false", content=raw, headers=headers
                    )
                    assert response.status_code == 503, response.text
                    assert response.headers["content-type"] == "application/problem+json"
                    assert "same message id" in response.text or "相同訊息 id" in response.text
        if path != "discord":
            async with asyncio.timeout(20):
                while not channel_env.messages:  # noqa: ASYNC110 - observe local HTTP peer
                    await asyncio.sleep(0.01)
            text = json.dumps(channel_env.messages, ensure_ascii=False)
            assert "重新傳送" in text or "相同訊息 id" in text
            assert "未受理" not in text and "配對碼" not in text
            if path == "line":
                assert all(m["method"] == "push" for m in channel_env.messages)
                assert "few minutes" in text  # Unknown locale: both languages.
        elif stopped:
            assert runner is not None
            declined = await runner
            assert declined["state"] == "unavailable"
            assert "尚未受理" in declined["response"]["parts"][0]
        async with connection("test") as conn:
            assert await store.receipt(conn, account, event) is None
        if path == "poll":
            offsets = [
                body.get("offset")
                for p, body, _ in channel_env.requests
                if p.endswith("getUpdates")
            ]
            assert offsets and all(offset is None for offset in offsets)
        gate.set()
        service._unreachable.clear()
        service._unavailable_chats.clear()
        if path == "poll":
            async with asyncio.timeout(30):
                while not any(  # noqa: ASYNC110 - observe polling acknowledgement at HTTP peer
                    p.endswith("getUpdates") and b.get("offset", 0) > 101
                    for p, b, _ in channel_env.requests
                ):
                    await asyncio.sleep(0.01)
            stop.set()
            assert runner is not None
            await runner
        elif path == "discord":
            assert runner is not None
            await runner
            if stopped:
                # A declined gateway event is never resumed when the database recovers.
                async with connection("test") as conn:
                    assert await store.receipt(conn, account, event) is None
                return
        else:
            await service.close()
            # Model the lifecycle notification after recovery, invalidating both the
            # registry's readiness result and the channel's generation-scoped backoff.
            db.registry.invalidate("test")
            record = await service.submit(account, event)
            assert "id" in record
        # A platform replay after a late completion must reuse exactly one receipt/job.
        first = await service.submit(account, event)
        again = await service.submit(account, event)
        assert first["id"] == again["id"]
        async with connection("test") as conn:
            count = await one(conn, "select count(*) n from channel_inbox")
            assert count and count["n"] == 1
    finally:
        gate.set()
        stop.set()
        if runner is not None and not runner.done():
            await asyncio.wait_for(runner, 30)
        await service.close()


@pytest.mark.parametrize("http_bridge", [False, True])
async def test_late_acceptance_is_shared_and_committed_once(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    http_bridge: bool,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.05
    account = "discord" if http_bridge else "tg"
    if http_bridge:
        # The last fixture account is Discord; opt this bridge into HTTP authentication.
        config = service.settings.channels_file
        config.write_text(config.read_text() + '\nsecret="test-secret-value-12345"\n')
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(
            conn, account, service.account(account).channel, "123", role="writer"
        )
    service._cache_route(account, "123", "test", target)
    entered, finish = asyncio.Event(), asyncio.Event()
    original = store.accept
    calls = 0

    async def slow_accept(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = await original(*args, **kwargs)
        entered.set()
        await finish.wait()  # The row exists but its transaction has not committed.
        return result

    monkeypatch.setattr(store, "accept", slow_accept)
    event = Inbound(id="late-commit", chat="123", text="/note 臺灣😀𠮷")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            for _ in range(3):
                if http_bridge:
                    response = await client.post(
                        "/channels/discord/discord",
                        json={"id": event.id, "channel_id": event.chat, "content": event.text},
                        headers={"Authorization": "Bearer test-secret-value-12345"},
                    )
                    assert response.status_code == 503, response.text
                else:
                    with pytest.raises(NotebookUnavailableError):
                        await service.submit(account, event, wait=False)
        await asyncio.wait_for(entered.wait(), 30)
        assert calls == 1
        async with db.connection() as conn:
            assert await store.receipt(conn, account, event) is None
        finish.set()
        await service.close()

        @asynccontextmanager
        async def still_cold(slug):
            pytest.fail("A committed receipt retry must not wait on another connection")
            yield  # pragma: no cover

        with monkeypatch.context() as patch:
            patch.setattr(db.registry, "connection", still_cold)
            if http_bridge:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                    base_url="http://local",
                ) as client:
                    response = await client.post(
                        "/channels/discord/discord",
                        json={"id": event.id, "channel_id": event.chat, "content": event.text},
                        headers={"Authorization": "Bearer test-secret-value-12345"},
                    )
                    assert response.status_code == 200, response.text
                    first = response.json()["items"][0]
            else:
                first = await service.submit(account, event)
            assert calls == 1
        second = await service.submit(account, event)
        assert first["id"] == second["id"]
        assert "not accepted" not in json.dumps(channel_env.messages)
        async with db.connection() as conn:
            count = await one(conn, "select count(*) n from channel_inbox")
            assert count and count["n"] == 1
            queued = await one(conn, "select count(*) n from jobs where kind='channel.inbound'")
            assert queued and queued["n"] == 1
    finally:
        finish.set()
        await service.close()


async def test_new_selection_supersedes_failed_peer_probe(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
    # A previous peer scan timed out, then this notebook accepted a binding.
    service._mark_unreachable("test")
    service._cache_route("tg", "123", "test", target)

    async def no_scan(*args):
        pytest.fail("Freshly selected notebook must not trigger a fallback scan")

    monkeypatch.setattr(service, "locate", no_scan)
    result = await service.receive("tg", Inbound(id="fresh-selection", chat="123", text="/status"))
    assert result["notebook"] == "test" and result["state"] == "queued"


async def test_one_stopped_notebook_leaves_events_unacknowledged(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped notebook declines polling and HTTP events once another notebook has answered."""
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    stop = asyncio.Event()
    runner: asyncio.Task[Any] | None = None
    try:
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "123", role="writer", language="zh-Hant")
        async with db.registry.connection("other") as conn, transaction(conn):
            await store.bind(conn, "tg", "telegram", "456", role="writer", language="zh-Hant")
        connection = db.registry.connection

        @asynccontextmanager
        async def test_stopped(slug):
            if slug == "test":
                raise ConnectionError("injected stopped notebook")
            async with connection(slug) as conn:
                yield conn

        monkeypatch.setattr(db.registry, "connection", test_stopped)
        adapter = service.adapter("tg")
        assert isinstance(adapter, Telegram)
        channel_env.updates.extend(
            [telegram("停機的筆記本", 101, 123), telegram("正常的筆記本", 102, 456)]
        )
        runner = asyncio.create_task(poll(service, "tg", adapter, stop))
        async with asyncio.timeout(60):
            while not any(  # noqa: ASYNC110
                p.endswith("getUpdates") and b.get("offset", 0) > 102
                for p, b, _ in channel_env.requests
            ):
                await asyncio.sleep(0.01)
        stop.set()
        await runner
        assert any("尚未受理" in m.get("text", "") for m in channel_env.messages)
        assert not any("/use" in m.get("text", "") for m in channel_env.messages)
        async with connection("other") as conn:
            count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 0

        channel_env.messages.clear()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            response = await client.post(
                "/channels/telegram/tg",
                content=json.dumps(telegram("停機的筆記本", 103, 123)).encode(),
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
            )
        assert response.status_code == 200, response.text
        assert any("尚未受理" in m.get("text", "") for m in channel_env.messages)

        # LINE acknowledges the decline. The other notebook answered, so this is not a hold.
        channel_env.messages.clear()
        async with connection("test") as conn, transaction(conn):
            await store.bind(conn, "line", "line", "789", role="writer", language="zh-Hant")
        raw = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "source": {"userId": "789"},
                        "replyToken": "one-shot",
                        "message": {"type": "text", "id": "line-stopped", "text": "停機"},
                    }
                ]
            }
        ).encode()
        signature = hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://local",
        ) as client:
            response = await client.post(
                "/channels/line/line",
                content=raw,
                headers={"X-Line-Signature": base64.b64encode(signature).decode()},
            )
        assert response.status_code == 200, response.text
        sent = json.dumps(channel_env.messages, ensure_ascii=False)
        assert "尚未受理" in sent and "was not accepted" in sent
    finally:
        stop.set()
        if runner is not None and not runner.done():
            await asyncio.wait_for(runner, 30)
        await service.close()
        await _drop_extra_users(db, users)


async def test_waiter_given_the_late_outcome_consumes_its_acknowledgement(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redelivery that waited for the outcome leaves nothing stale for later requests."""
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.05
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "tg", "telegram", "123", role="writer")
    service._cache_route("tg", "123", "test", target)
    entered, finish = asyncio.Event(), asyncio.Event()
    original = store.accept

    async def slow_accept(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await finish.wait()
        return result

    monkeypatch.setattr(store, "accept", slow_accept)
    event = Inbound(id="late-waiter", chat="123", text="/note 臺灣")
    key = ("tg", "123", event.id)
    try:
        with pytest.raises(NotebookUnavailableError):
            await service.submit("tg", event, wait=False)  # answered 503; attempt continues
        waiter = asyncio.create_task(service.submit("tg", event))  # the redelivery joins it
        await asyncio.wait_for(entered.wait(), 30)
        finish.set()
        received = await asyncio.wait_for(waiter, 30)
        assert "id" in received
        assert key not in service._accepted_ingress
        again = await service.submit("tg", event)
        assert again["id"] == received["id"]
    finally:
        finish.set()
        await service.close()


async def test_failed_extra_notebook_initialization_drops_owned_schema(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import oracledb
    from conftest import admin_args

    from glm.db import lifecycle

    created: list[str] = []

    async def fail_initialization(registry, slug, title, embedding):
        created.append((await registry.entries())[slug].user)
        raise RuntimeError("injected initialization failure")

    monkeypatch.setattr(lifecycle, "initialize", fail_initialization)
    with pytest.raises(RuntimeError, match="injected initialization failure"):
        await _create_extra_notebooks(db, monkeypatch, ("failed_init",))
    assert len(created) == 1
    async with oracledb.connect_async(**admin_args()) as conn:
        count = await one(
            conn, "select count(*) n from dba_users where username=:name", {"name": created[0]}
        )
    assert count and count["n"] == 0


async def test_cold_discord_decline_includes_both_languages(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    connection = db.registry.connection
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "discord", "discord", "123", language="zh-Hant")

    @asynccontextmanager
    async def stopped(slug):
        raise ConnectionError("injected stopped database")
        yield  # pragma: no cover

    monkeypatch.setattr(db.registry, "connection", stopped)
    event = service.adapter("discord").receive(
        {"id": "cold-discord", "channel_id": "123", "content": "資料在哪裡？"}
    )[0]
    try:
        assert event.language == "en"  # The gateway supplied no locale.
        result = await discord_receive(service, "discord", event)
        text = result["response"]["parts"][0]
        assert "尚未受理" in text and "not accepted" in text
        service._cache_route("discord", "123", "test", target)
        result = await discord_receive(service, "discord", event.model_copy(update={"id": "warm"}))
        text = result["response"]["parts"][0]
        assert "尚未受理" in text and "not accepted" not in text
        async with connection("test") as conn:
            count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 0
    finally:
        await service.close()


@pytest.mark.measure
async def test_cold_matrix(db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch):
    """Same command before/after; injected acquisition latency, no fake database."""
    connection = db.registry.connection
    async with connection("test") as conn, transaction(conn):
        for account, channel in (
            ("tg", "telegram"),
            ("line", "line"),
            ("discord", "discord"),
            ("hook", "webhook"),
        ):
            await store.bind(conn, account, channel, "123", role="writer", language="zh-Hant")
    app = create_app(registry=db.registry)
    telegram_id = 100
    for delay in (3, 15, None):
        for path in ("poll", "telegram", "line", "discord", "webhook"):
            for kind, text in (
                ("pair", "/pair CODE"),
                ("question", "資料在哪裡？"),
                ("link", "https://example.org/paper"),
                ("file", ""),
                ("command", "/status"),
            ):
                service = Runtime(db.registry)
                vars(db.registry)["_channels_runtime"] = service
                account = {"poll": "tg", "telegram": "tg", "webhook": "hook"}.get(path, path)
                identity = f"matrix-{delay}-{path}-{kind}"
                async with connection("test") as conn, transaction(conn):
                    if kind == "pair":
                        code = await store.pair_code(conn, account, "writer")
                        text = f"/pair {code.code}"
                payload: dict[str, Any] = {
                    "id": identity,
                    "chat": "123",
                    "text": text,
                    "language": "zh-Hant",
                }
                if kind == "file":
                    payload["attachments"] = [{"id": "pdf", "filename": "paper.pdf"}]
                event = Inbound.model_validate(payload)

                @asynccontextmanager
                async def delayed(slug, delay=delay):
                    if delay is None:
                        raise ConnectionError("injected stopped notebook")
                    await asyncio.sleep(delay)
                    async with connection(slug) as conn:
                        yield conn

                before = len(channel_env.messages)
                start = time.perf_counter()
                with monkeypatch.context() as patch:
                    patch.setattr(db.registry, "connection", delayed)
                    if path in {"poll", "discord"}:
                        try:
                            record = await (
                                service.submit(account, event)
                                if path == "poll"
                                else service.receive(account, event)
                            )
                            outcome = record["state"]
                        except NotebookUnavailableError:
                            outcome = "retry (offset retained)" if path == "poll" else "declined"
                            if path == "discord":
                                await service._reply_unavailable(
                                    account, event, event.language, gateway=True
                                )
                    else:
                        headers = {"Authorization": "Bearer test-secret-value-12345"}
                        if path == "telegram":
                            telegram_id += 1
                            payload = telegram(text, telegram_id, attachment=kind == "file")
                            headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"}
                        elif path == "line":
                            payload = {
                                "events": [
                                    {
                                        "type": "message",
                                        "webhookEventId": identity,
                                        "source": {"type": "user", "userId": "123"},
                                        "replyToken": "reply",
                                        "message": {"id": identity, "type": "text", "text": text},
                                    }
                                ]
                            }
                            if kind == "file":
                                payload["events"][0]["message"] = {
                                    "id": identity,
                                    "type": "file",
                                    "fileName": "paper.pdf",
                                }
                        raw = json.dumps(payload).encode()
                        if path == "line":
                            headers = {
                                "X-Line-Signature": base64.b64encode(
                                    hmac.new(
                                        b"test-secret-value-12345", raw, hashlib.sha256
                                    ).digest()
                                ).decode()
                            }
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app), base_url="http://local"
                        ) as client:
                            response = await client.post(
                                f"/channels/{path}/{account}?wait=false",
                                content=raw,
                                headers=headers,
                            )
                        outcome = str(response.status_code)
                    elapsed = time.perf_counter() - start
                    await service.close()
                async with connection("test") as conn:
                    counts = await one(conn, "select count(*) n from channel_inbox")
                messages = channel_env.messages[before:]
                print(
                    json.dumps(
                        {
                            "delay": delay,
                            "path": path,
                            "kind": kind,
                            "elapsed": round(elapsed, 3),
                            "outcome": outcome,
                            "messages": messages,
                            "stored_total": counts["n"] if counts else None,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
