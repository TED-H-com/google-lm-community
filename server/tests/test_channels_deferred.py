"""D5g: real ingress and Oracle, with a peer that accepts TCP but never answers."""

# ruff: noqa: F811
import asyncio
import base64
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import (  # noqa: F401
    _create_extra_notebooks,
    _drop_extra_users,
    channel_env,
    notebook_outage,
)

from glm.api.app import create_app
from glm.channels.service import Runtime, runtime
from glm.channels.types import Binding, Inbound
from glm.db.session import SafeConnection
from glm.db.sql import Connection, execute, one, transaction
from glm.store import channels as store


def request(account: str, text: str, identity: int = 701) -> tuple[str, dict[str, Any]]:
    if account == "tg":
        return "/channels/telegram/tg", {
            "json": telegram(text, identity),
            "headers": {"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
        }
    if account == "hook":
        return "/channels/webhook/hook?wait=false", {
            "json": {"id": str(identity), "chat": "123", "text": text},
            "headers": {"Authorization": "Bearer test-secret-value-12345"},
        }
    raw = json.dumps(
        {
            "events": [
                {
                    "type": "message",
                    "timestamp": int(time.time() * 1000),
                    "replyToken": "fresh-token",
                    "source": {"type": "user", "userId": "123"},
                    "message": {"type": "text", "id": str(identity), "text": text},
                }
            ]
        }
    ).encode()
    return "/channels/line/line", {
        "content": raw,
        "headers": {
            "X-Line-Signature": base64.b64encode(
                hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
            ).decode()
        },
    }


@asynccontextmanager
async def post_during_outage(
    service: Runtime,
    account: str,
    connected: asyncio.Event,
    post: Coroutine[Any, Any, httpx.Response],
) -> AsyncIterator[asyncio.Task[httpx.Response]]:
    """Wait for both the silent TCP peer and the real notebook's complete lookup."""
    # Commands cut off the receipt scan at the short deadline. Give the live
    # notebook time to answer while the test holds the other peer silent.
    service.settings.channel_lookup_timeout = 3
    service.settings.channel_database_timeout = 5
    connected.clear()
    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        caller = group.create_task(post)
        await connected.wait()
        progress = service._ingress_progress[(account, "123", "701")]
        if not progress.answered:
            await progress.changed.wait()
        assert progress.answered
        assert not caller.done()
        yield caller


@pytest.mark.parametrize("account", ["tg", "line", "hook"])
@pytest.mark.parametrize("command", ["ordinary", "pair", "use"])
async def test_partial_outage_decline_completes_initial_http(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
    command: str,
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    channel = service.account(account).channel
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            code = await store.pair_code(conn, account, "writer")
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, account, channel, "123", role="writer")
        text = {"ordinary": "question", "pair": "/pair " + code.code, "use": "/use other"}[command]
        path, kwargs = request(account, text)
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            started = time.monotonic()
            async with post_during_outage(
                service, account, peer.accepted, client.post(path, **kwargs)
            ) as caller:
                response = await caller
            elapsed = time.monotonic() - started
            assert response.status_code == (202 if account == "hook" else 200), response.text
            result = response.json() if account == "hook" else response.json()["items"][0]
            assert result["state"] == "unavailable"
            wait = (
                service.settings.channel_database_timeout
                if command == "ordinary"
                else service.settings.channel_lookup_timeout
            )
            assert wait <= elapsed < service.settings.channel_database_timeout + 2
            assert not service._accepted_ingress
        for slug in ("test", "other"):
            async with db.registry.connection(slug) as conn:
                assert await store.receipt(conn, account, Inbound(id="701", chat="123")) is None
                count = await one(conn, "select count(*) n from channel_inbox")
                assert count and count["n"] == 0
        async with db.connection() as conn:
            assert (await store.binding(conn, target.id)).selected_at == target.selected_at
        async with db.registry.connection("other") as conn:
            row = await one(conn, "select used_at from channel_pairings")
            assert row and row["used_at"] is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("command", ["ordinary", "pair", "use"])
async def test_cancelled_line_decline_finishes_with_push_and_cached_redelivery(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    try:
        async with db.registry.connection("other") as conn, transaction(conn):
            code = await store.pair_code(conn, "line", "writer")
        async with db.connection() as conn, transaction(conn):
            await store.bind(conn, "line", "line", "123", role="writer")
        text = {"ordinary": "question", "pair": "/pair " + code.code, "use": "/use other"}[command]
        path, kwargs = request("line", text)
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            async with post_during_outage(
                service, "line", peer.accepted, client.post(path, **kwargs)
            ) as caller:
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
            key = ("line", "123", "701")
            result = await asyncio.wait_for(asyncio.shield(service._ingress[key]), 10)
            assert result["state"] == "unavailable"
            assert key in service._accepted_ingress
            assert len(channel_env.messages) == 1
            assert channel_env.messages[0]["method"] == "push"
            assert "replyToken" not in channel_env.messages[0]
            replay = await client.post(path, **kwargs)
            assert replay.status_code == 200, replay.text
            assert len(channel_env.messages) == 1
            assert key not in service._accepted_ingress
        for slug in ("test", "other"):
            async with db.registry.connection(slug) as conn:
                assert await store.receipt(conn, "line", Inbound(id="701", chat="123")) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("permanent", [False, True])
async def test_silent_peer_decline_delivery_failure(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, permanent: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    path, kwargs = request("tg", "question")
    try:
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            channel_env.faults["sendMessage"] = [403 if permanent else 503]
            async with post_during_outage(
                service, "tg", peer.accepted, client.post(path, **kwargs)
            ) as caller:
                response = await caller
            assert response.status_code == (200 if permanent else 503), response.text
            assert not service._accepted_ingress
            if not permanent:
                async with post_during_outage(
                    service, "tg", peer.accepted, client.post(path, **kwargs)
                ) as retry:
                    again = await retry
                assert again.status_code == 200, again.text
                assert again.json()["items"][0]["state"] == "unavailable"
        for slug in ("test", "other"):
            async with db.registry.connection(slug) as conn:
                assert await store.receipt(conn, "tg", Inbound(id="701", chat="123")) is None
    finally:
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("account", ["tg", "line", "hook"])
async def test_zero_answers_do_not_extend_http(
    db: Sandbox, channel_env: Platforms, account: str
) -> None:
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.3
    service.settings.channel_database_timeout = 1.5
    path, kwargs = request(account, "question")
    try:
        async with (
            notebook_outage(db, "test", silent=True),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            started = time.monotonic()
            response = await client.post(path, **kwargs)
            assert response.status_code == 503
            assert time.monotonic() - started < 0.8
            assert service._ingress
            await asyncio.gather(*service._ingress.values(), return_exceptions=True)
            assert not service._accepted_ingress
        assert "was not accepted" not in json.dumps(channel_env.messages)
        async with db.connection() as conn:
            assert await store.receipt(conn, account, Inbound(id="701", chat="123")) is None
    finally:
        await service.close()


async def test_redelivery_does_not_restart_decline_completion_budget(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.4
    service.settings.channel_database_timeout = 4.0
    pending_sent = asyncio.Event()
    sending = asyncio.Event()
    release = asyncio.Event()
    bound_receipt = store.bound_receipt
    adapter = service.adapter("hook")
    send = adapter.send

    async def held_lookup(conn: Connection, account: str, event: Inbound) -> dict[str, Any] | None:
        # Make the first POST time out with zero answers even on a fast database.
        await pending_sent.wait()
        return await bound_receipt(conn, account, event)

    async def held_send(event: Inbound, text: str, **kwargs: Any) -> str:
        if kwargs["key"].startswith("pending:"):
            result = await send(event, text, **kwargs)
            pending_sent.set()
            return result
        sending.set()
        await release.wait()
        return await send(event, text, **kwargs)

    monkeypatch.setattr(store, "bound_receipt", held_lookup)
    monkeypatch.setattr(adapter, "send", held_send)
    path, kwargs = request("hook", "question")
    try:
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            first = await client.post(path, **kwargs)
            assert first.status_code == 503
            key = ("hook", "123", "701")
            attempt = service._ingress[key]
            progress = service._ingress_progress[key]
            async with asyncio.timeout(10):
                await peer.accepted.wait()
                await pending_sent.wait()
                await progress.changed.wait()
                assert progress.answered
                deadline = progress.deadline
                # Keep the peer silent through the database deadline, then hold the decline.
                await sending.wait()
            assert progress.phase == "declining"
            assert len(channel_env.messages) == 1
            assert "Retry the same events" in channel_env.messages[0]["text"]

            loop = asyncio.get_running_loop()
            started = loop.time()
            second = await client.post(path, **kwargs)
            assert second.status_code == 503
            assert service._ingress[key] is attempt
            assert service._ingress_progress[key].deadline == deadline
            # Only the short HTTP wait remains, never another four-second database budget.
            assert deadline <= loop.time() < started + 2.0

            release.set()
            await asyncio.wait_for(asyncio.shield(attempt), 5)
            third = await client.post(path, **kwargs)
            assert third.status_code == 202
            assert third.json()["state"] == "unavailable"
            assert len(channel_env.messages) == 2
            assert "was not accepted" in channel_env.messages[1]["text"]
            assert not service._accepted_ingress
        for slug in ("test", "other"):
            async with db.registry.connection(slug) as conn:
                assert await store.receipt(conn, "hook", Inbound(id="701", chat="123")) is None
    finally:
        release.set()
        await service.close()
        await _drop_extra_users(db, users)


async def test_mixed_silent_line_batch_retains_decline_while_sibling_accepts(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.5
    service.settings.channel_database_timeout = 1.5
    release = asyncio.Event()
    accepting = asyncio.Event()
    accept = store.accept

    async def held_accept(
        conn: Connection, binding: Binding, event: Inbound, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        result = await accept(conn, binding, event, *args, **kwargs)
        if event.id == "702":
            accepting.set()
            await release.wait()
        return result

    monkeypatch.setattr(store, "accept", held_accept)
    try:
        async with db.connection() as conn, transaction(conn):
            target = await store.bind(conn, "line", "line", "456", role="writer")
            await execute(
                conn,
                "update channel_bindings set selected_at=systimestamp-interval '25' hour "
                "where id=:id",
                {"id": target.id},
            )
        path, kwargs = request("line", "question")
        payload = json.loads(kwargs["content"])
        payload["events"].append(
            {
                "type": "message",
                "source": {"type": "user", "userId": "456"},
                "message": {"type": "text", "id": "702", "text": "question"},
            }
        )
        raw = json.dumps(payload).encode()
        kwargs["content"] = raw
        kwargs["headers"]["X-Line-Signature"] = base64.b64encode(
            hmac.new(b"test-secret-value-12345", raw, hashlib.sha256).digest()
        ).decode()
        async with (
            notebook_outage(db, "other", silent=True),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            started = time.monotonic()
            first = await client.post(path, **kwargs)
            assert first.status_code == 503
            assert time.monotonic() - started < 1.2
            await asyncio.wait_for(accepting.wait(), 2)
            decline_key = ("line", "123", "701")
            await asyncio.wait_for(asyncio.shield(service._ingress[decline_key]), 2)
            assert decline_key in service._accepted_ingress
            second = await client.post(path, **kwargs)
            assert second.status_code == 503
            assert decline_key in service._accepted_ingress
            accepted = service._ingress[("line", "456", "702")]
            release.set()
            await asyncio.wait_for(asyncio.shield(accepted), 2)
            third = await client.post(path, **kwargs)
            assert third.status_code == 200, third.text
            assert [item["state"] for item in third.json()["items"]] == ["unavailable", "queued"]
            declines = [
                m
                for m in channel_env.messages
                if m.get("to") == "123" and "was not accepted" in json.dumps(m)
            ]
            assert len(declines) == 1
            assert not service._accepted_ingress
        async with db.connection() as conn:
            assert await store.receipt(conn, "line", Inbound(id="701", chat="123")) is None
            assert await store.receipt(conn, "line", Inbound(id="702", chat="456"))
            count = await one(conn, "select count(*) n from channel_inbox")
            assert count and count["n"] == 1
    finally:
        release.set()
        await service.close()
        await _drop_extra_users(db, users)


async def test_pair_here_enters_acceptance_without_extending_slow_write(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    redeeming = asyncio.Event()
    release = asyncio.Event()
    redeem = store.redeem

    async def held_redeem(
        conn: Connection, code: str, account: str, channel: str, event: Inbound
    ) -> Binding | None:
        result = await redeem(conn, code, account, channel, event)
        redeeming.set()
        await release.wait()
        return result

    monkeypatch.setattr(store, "redeem", held_redeem)
    try:
        async with db.connection() as conn, transaction(conn):
            code = await store.pair_code(conn, "hook", "writer")
        path, kwargs = request("hook", "/pair " + code.code)
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            async with post_during_outage(
                service, "hook", peer.accepted, client.post(path, **kwargs)
            ) as caller:
                await redeeming.wait()
                # HTTP must stop waiting while the actual write is still held.
                first = await asyncio.wait_for(caller, 2)
            assert first.status_code == 503
            key = ("hook", "123", "701")
            assert service._ingress_progress[key].phase == "accepting"
            attempt = service._ingress[key]
            assert not attempt.cancelled()
            release.set()
            # Selection propagation may also wait out the silent peer.
            await asyncio.wait_for(asyncio.shield(attempt), 10)
            second = await client.post(path, **kwargs)
            assert second.status_code == 202
            assert second.json()["state"] == "completed"
        async with db.connection() as conn:
            assert await store.receipt(conn, "hook", Inbound(id="701", chat="123"))
            count = await one(conn, "select count(*) n from channel_inbox")
            assert count and count["n"] == 1
            code_row = await one(conn, "select used_at from channel_pairings")
            assert code_row and code_row["used_at"] is not None
        assert "was not accepted" not in json.dumps(channel_env.messages)
    finally:
        release.set()
        await service.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("lost_ack", [False, True])
async def test_pairing_hint_race_requires_confirmed_no_target_transaction(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, lost_ack: bool
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    available = store.pairing_available
    commit = SafeConnection.commit
    raced = False

    async def stale_hint(conn: Connection, code: str, account: str) -> bool:
        nonlocal raced
        result = await available(conn, code, account)
        if result:
            async with db.connection() as other, transaction(other):
                await execute(other, "update channel_pairings set used_at=systimestamp")
            raced = True
        return result

    async def maybe_lost_ack(conn: SafeConnection) -> None:
        await commit(conn)
        if raced and lost_ack:
            raise ConnectionError("No-target commit acknowledgement lost")

    try:
        async with db.connection() as conn, transaction(conn):
            code = await store.pair_code(conn, "hook", "writer")
        monkeypatch.setattr(store, "pairing_available", stale_hint)
        monkeypatch.setattr(SafeConnection, "commit", maybe_lost_ack)
        path, kwargs = request("hook", "/pair " + code.code)
        async with (
            notebook_outage(db, "other", silent=True) as peer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
                base_url="http://local",
            ) as client,
        ):
            async with post_during_outage(
                service, "hook", peer.accepted, client.post(path, **kwargs)
            ) as caller:
                first = await caller
            if first.status_code == 503:
                await asyncio.gather(*service._ingress.values())
                first = await client.post(path, **kwargs)
            assert first.status_code == 202
            assert first.json()["state"] == ("unconfirmed" if lost_ack else "unavailable")
            assert raced
        assert (
            "Could not check that pairing code" in json.dumps(channel_env.messages)
        ) is not lost_ack
        async with db.connection() as conn:
            assert await store.receipt(conn, "hook", Inbound(id="701", chat="123")) is None
            count = await one(conn, "select count(*) n from channel_bindings")
            assert count and count["n"] == 0
    finally:
        monkeypatch.setattr(SafeConnection, "commit", commit)
        await service.close()
        await _drop_extra_users(db, users)
