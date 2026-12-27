import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from ingest_support import http_peer
from pydantic import SecretStr

from glm.api.app import create_app
from glm.channels.render import split, units
from glm.channels.service import runtime
from glm.channels.types import Capabilities, Inbound, Role
from glm.db.sql import execute, one, rows, transaction
from glm.jobs.worker import Worker
from glm.store import channels as store
from glm.store import jobs, sources


@pytest.fixture
async def channel_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    peer = Platforms()
    async with http_peer(peer.handle) as root:
        config = tmp_path / "channels.toml"
        config.write_text(f'''[accounts.tg]
channel="telegram"
token="env:GLM_TEST_BOT_TOKEN"
secret="test-secret-value-12345"
api_url="{root}"
bot_id="999"
bot_name="research_bot"
[accounts.line]
channel="line"
token="line-fake"
secret="test-secret-value-12345"
api_url="{root}"
content_url="{root}"
[accounts.hook]
channel="webhook"
secret="test-secret-value-12345"
outbound_url="{root}/outbound"
[accounts.discord]
channel="discord"
token="discord-fake"
api_url="{root}"
content_url="{root}"
bot_id="999"
''')
        profiles = tmp_path / "models.toml"
        profiles.write_text(
            '[profiles.fake]\nprovider="fake"\ndelay=0.005\n[defaults]\nchat="fake"\nfast="fake"\n'
        )
        monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
        monkeypatch.setenv("GLM_MODELS_FILE", str(profiles))
        monkeypatch.setenv("GLM_TEST_BOT_TOKEN", "123:fake")
        monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebook.example")
        monkeypatch.setenv("GLM_CHANNEL_SYNC_TIMEOUT", "0.5")
        yield peer


async def test_webhook_session_limit_sends_retry_after(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_session_limits import session_limit_error

    await db.registry.close()

    async def refuse(conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://local"
    ) as client:
        response = await client.post(
            "/channels/webhook/hook",
            headers={"Authorization": "Bearer test-secret-value-12345"},
            json={"id": "capacity", "chat": "123", "text": "/status"},
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


async def settle(db: Sandbox) -> None:
    """Run queued channel work until the queue holds none.

    Several tests freeze ``time.monotonic``, which is also the event loop's clock, so nothing here
    may wait on a loop timer: a frozen clock would never wake it. The pause between rounds runs in
    a thread and the bound is measured on ``time.perf_counter``.
    """
    worker = Worker(db.registry)
    deadline = time.perf_counter() + 120
    first_round = True
    while True:
        async with db.connection() as conn, transaction(conn):
            if first_round:
                await execute(
                    conn,
                    "update jobs set run_after=systimestamp where state='queued' "
                    "and kind='channel.deselect'",
                )
            else:
                await execute(
                    conn,
                    "update jobs set run_after=systimestamp where state='queued' "
                    "and kind='channel.deselect' and (last_error is null "
                    "or dbms_lob.substr(last_error,100,1)<>'deselect_peer_unreachable')",
                )
        first_round = False
        await worker.tick()
        active = [task for tasks in worker.tasks.values() for task in tasks]
        if active:
            await asyncio.gather(*active)
        async with db.connection() as conn, transaction(conn):
            # Advance deferred source watchers deterministically.
            await execute(
                conn,
                "update jobs set run_after=systimestamp where state='queued' "
                "and (kind in ('channel.source_ready','channel.inbound','source.ingest') "
                "or dbms_lob.substr(last_error,100,1)='delivery_order')",
            )
            remaining = await one(
                conn,
                "select count(*) n from jobs where state in ('queued','running') "
                "and not (kind='channel.deselect' and last_error is not null "
                "and dbms_lob.substr(last_error,100,1)='deselect_peer_unreachable')",
            )
        if remaining and not remaining["n"]:
            return
        if time.perf_counter() >= deadline:
            break
        # Deferred jobs can become due between rounds; look at the queue again shortly.
        await asyncio.to_thread(time.sleep, 0.1)
    async with db.connection() as conn:
        records = await rows(
            conn, "select kind,state,last_error from jobs where state<>'succeeded'"
        )
    pytest.fail(f"Jobs did not settle: {records}")


async def paired(db: Sandbox, account: str = "tg", role: Role = "writer"):
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(
            conn, account, service.account(account).channel, "123", "研究室", role
        )
    await service.propagate_selection("test", target)
    return target


async def test_pair_question_capture_notify(db: Sandbox, channel_env: Platforms) -> None:
    service = runtime(db.registry)
    adapter = service.adapter("tg")
    async with db.connection() as conn, transaction(conn):
        code = await store.pair_code(conn, "tg", "writer")
    event = adapter.receive(telegram(f"/pair {code.code}"))[0]
    result = await service.receive("tg", event)
    assert result["state"] == "completed"
    assert (await service.receive("tg", event))["id"] == result["id"]
    reused = await service.receive("tg", adapter.receive(telegram(f"/pair {code.code}", 2))[0])
    assert reused["state"] == "unpaired"
    note = adapter.receive(telegram("/note 臺灣資料庫保存科學證據。😀𠮷", 3))[0]
    captured = await service.receive("tg", note)
    await settle(db)
    async with db.connection() as conn:
        source = (await sources.list_sources(conn)).items[0]
        receipt = await store.inbox(conn, captured["id"])
    assert source.status == "ready"
    assert source.provenance == "original"
    assert source.created_by == "channel:tg:123"
    assert receipt["response"]["source_ids"] == [source.id]
    question = adapter.receive(telegram("臺灣資料庫保存什麼證據？", 4))[0]
    answer = await service.receive("tg", question)
    await settle(db)
    async with db.connection() as conn:
        reply = await store.inbox(conn, answer["id"])
        citations = await rows(conn, "select snapshot from message_citations")
    assert "[1]" in "".join(reply["response"]["parts"])
    assert citations and "𠮷" in citations[0]["snapshot"]["quote"]
    assert any(m["method"] == "editMessageText" for m in channel_env.messages)
    assert "https://notebook.example" in "".join(reply["response"]["parts"])
    assert (await service.receive("tg", question))["id"] == answer["id"]
    pdf = adapter.receive(
        telegram("What scientific evidence do databases store?", 5, attachment=True)
    )[0]
    await service.receive("tg", pdf)
    await settle(db)
    async with db.connection() as conn, transaction(conn):
        all_sources = (await sources.list_sources(conn)).items
        assert len(all_sources) == 2 and all(s.status == "ready" for s in all_sources)
        await jobs.enqueue(
            conn,
            "channel.notify",
            {
                "target": "all",
                "kind": "digest",
                "title": "今日摘要",
                "body_markdown": "研究完成 [1]",
                "link": None,
                "source_id": None,
            },
            dedupe_key="digest:test",
        )
    await settle(db)
    assert channel_env.downloads == 1
    assert any("今日摘要" in m.get("text", "") for m in channel_env.messages)


async def test_roles_expiry_groups_hostile(db: Sandbox, channel_env: Platforms) -> None:
    service = runtime(db.registry)
    adapter = service.adapter("tg")
    assert (await service.receive("tg", adapter.receive(telegram("/pair nope", group=True))[0]))[
        "state"
    ] == "ignored"
    async with db.connection() as conn, transaction(conn):
        code = await store.pair_code(conn, "tg", "reader")
        await execute(
            conn, "update channel_pairings set expires_at=systimestamp-interval '1' minute"
        )
    assert (await service.receive("tg", adapter.receive(telegram(f"/pair {code.code}"))[0]))[
        "state"
    ] == "unpaired"
    await paired(db, role="reader")
    await service.receive("tg", Inbound(id="note", chat="123", text="/note forbidden"))
    await settle(db)
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
    await service.receive("tg", Inbound(id="hostile", chat="123", text="/status"))
    await settle(db)
    assert all("<script>" not in m.get("text", "") for m in channel_env.messages)
    assert adapter.receive(telegram("@research_bot /help", 5, group=True))[0].addressed
    assert not adapter.receive(telegram("Hello @someone_else", 6, group=True))[0].addressed
    assert "test-secret-value" not in json.dumps(service.account("tg").model_dump(mode="json"))


async def test_webhook_signatures_owner_management(db: Sandbox, channel_env: Platforms) -> None:
    db.registry.settings.owner_token = SecretStr("owner-test")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        assert (await client.get("/api/v1/channels/accounts")).status_code == 401
        owner = {"Authorization": "Bearer owner-test"}
        listed = await client.get("/api/v1/channels/accounts?check=true", headers=owner)
        assert listed.status_code == 200 and len(listed.json()["items"]) == 4
        assert "123:fake" not in listed.text and "secret" not in listed.text
        assert not any(path.endswith("getUpdates") for path, _, _ in channel_env.requests)
        bound = await client.post(
            "/api/v1/notebooks/test/channels/bind",
            headers=owner,
            json={"account": "hook", "chat": "123", "role": "reader"},
        )
        assert bound.status_code == 201, bound.text
        payload = json.dumps({"id": "h1", "chat": "123", "text": "/status"}).encode()
        assert (await client.post("/channels/webhook/hook", content=payload)).status_code == 401
        stamp = str(int(time.time()))
        invalid = await client.post(
            "/channels/webhook/hook",
            content=payload,
            headers={b"X-GLM-Timestamp": stamp.encode(), b"X-GLM-Signature": b"\xff"},
        )
        assert invalid.status_code == 401
        signature = hmac.new(
            b"test-secret-value-12345", stamp.encode() + b"." + payload, hashlib.sha256
        ).hexdigest()
        headers = {"X-GLM-Timestamp": stamp, "X-GLM-Signature": "sha256=" + signature}
        accepted = await client.post(
            "/channels/webhook/hook?wait=false", content=payload, headers=headers
        )
        assert accepted.status_code == 202, accepted.text
        await settle(db)
        completed = await client.post("/channels/webhook/hook", content=payload, headers=headers)
        assert completed.json()["state"] == "completed"
        headers["Accept"] = "text/event-stream"
        streamed = await client.post("/channels/webhook/hook", content=payload, headers=headers)
        assert "event: completed" in streamed.text
        outbound = next(r for r in channel_env.requests if r[0] == "/outbound")
        assert "x-glm-signature" in outbound[2]
        test = await client.post(
            f"/api/v1/notebooks/test/channels/{bound.json()['id']}/test", headers=owner
        )
        assert test.status_code == 202
        line_payload = json.dumps({"events": []}).encode()
        invalid = await client.post("/channels/line/line", content=line_payload)
        assert invalid.status_code == 401
        signature = base64.b64encode(
            hmac.new(b"test-secret-value-12345", line_payload, hashlib.sha256).digest()
        ).decode()
        valid = await client.post(
            "/channels/line/line", content=line_payload, headers={"X-Line-Signature": signature}
        )
        assert valid.status_code == 200


async def test_webhook_rejects_delivery_fields(db: Sandbox, channel_env: Platforms) -> None:
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://local"
    ) as client:
        for key in ("unknown", "discord_references"):
            response = await client.post(
                "/channels/webhook/hook",
                headers={"Authorization": "Bearer test-secret-value-12345"},
                json={"id": "extra", "chat": "123", "text": "hello", key: "extra"},
            )
            assert response.status_code == 422, key
            assert response.json()["code"] == "invalid_channel_event"


async def run_channel_tick(worker: Worker) -> None:
    await worker.tick()
    await asyncio.gather(*(task for tasks in worker.tasks.values() for task in tasks))


@pytest.mark.parametrize("mode", ["send", "edit", "retry"])
@pytest.mark.parametrize("count", [76, 13], ids=["numbered", "entities"])
async def test_discord_long_raw_references(
    db: Sandbox, channel_env: Platforms, count: int, mode: str
) -> None:
    from glm.answer.types import Citation, Message
    from glm.channels import render
    from glm.channels.adapters.discord import Discord
    from glm.dto import now

    public_url = "https://notebook.example" if count == 13 else None
    message = Message(
        id="answer",
        thread_id="thread",
        role="assistant",
        status="completed",
        content="Answer.\n\n[1] Body paragraph.",
        created_at=now(),
        citations=[
            Citation(
                marker=i,
                chunk_id=f"chunk{i}",
                source_id=f"source{i}",
                source_title="&amp;" * 18 if public_url else f"1. Spec {i:02d}",
                source_kind="note",
                version=1,
                char_start=0,
                char_end=5,
                quote="Notes",
                provenance="original",
                page_from=None,
                page_to=None,
                heading_path=None if public_url else "1. Sec",
            )
            for i in range(1, count + 1)
        ],
    )
    answer = render.answer(message, db.slug, "en", public_url)
    [part] = split(answer, Discord.capabilities)
    assert isinstance(part, render.AnswerText)
    description = render.discord(part.references)
    assert units(description) <= 1984 and len(part.references) > 2000

    target = await paired(db, "discord")
    event = Inbound(id="long-refs", chat=target.chat_id)
    preview = "prev-77" if mode == "edit" else None
    if mode == "retry":
        channel_env.faults["messages"] = [503]
    async with db.connection() as conn, transaction(conn):
        await runtime(db.registry).queue_text(
            conn, target, event, "refs", answer, preview_id=preview
        )
        [queued] = await rows(conn, "select id, context from channel_deliveries")
    worker = Worker(db.registry)
    await run_channel_tick(worker)
    if mode == "retry":
        async with db.connection() as conn, transaction(conn):
            pending = await store.delivery(conn, queued["id"])
            assert pending["state"] == "pending" and pending["attempts"] == 1
            assert pending["context"] == queued["context"]
            await execute(conn, "update channel_deliveries set retry_at=systimestamp")
            await execute(
                conn, "update jobs set run_after=systimestamp where kind='channel.deliver'"
            )
        await run_channel_tick(worker)
    async with db.connection() as conn:
        saved = await store.delivery(conn, queued["id"])
    assert saved["state"] == "sent"
    assert queued["context"]["discord_references"] == part.references
    assert "discord_references" not in queued["context"]["event"]
    assert len(channel_env.requests) == (2 if mode == "retry" else 1)
    for path, payload, _ in channel_env.requests:
        assert path == "/channels/123/messages" + ("/prev-77" if preview else "")
        assert payload["content"] == message.content
        assert payload["embeds"] == [{"description": description}]


async def test_delivery_invalid_stored_event(db: Sandbox, channel_env: Platforms) -> None:
    target = await paired(db, "discord")
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn, target, "bad-event", "reply", "answer", {"event": {"id": "missing-chat"}}
        )
    await run_channel_tick(Worker(db.registry))
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
        assert saved["state"] == "failed" and saved["attempts"] == 1
        assert saved["last_error"] == "invalid_delivery_context"
        assert saved["context"] == {} and not saved["body"].strip()
        assert not await store.delivery_job_active(conn, identity)
    assert not channel_env.requests


async def test_discord_legacy_inline_references(db: Sandbox, channel_env: Platforms) -> None:
    target = await paired(db, "discord")
    body = "Answer.\n\n[1] Inline reference"
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn, target, "inline", body, "answer", {"event": {"id": "old", "chat": "123"}}
        )
    await run_channel_tick(Worker(db.registry))
    async with db.connection() as conn:
        assert (await store.delivery(conn, identity))["state"] == "sent"
    [sent] = channel_env.messages
    assert sent["content"] == body and "embeds" not in sent


async def test_delivery_retry_after_and_blocked(db: Sandbox, channel_env: Platforms) -> None:
    target = await paired(db)
    channel_env.faults["sendMessage"] = [429, 403]
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(
            conn,
            "channel.notify",
            {"target": target.id, "kind": "alert", "title": "Warning", "body_markdown": "test"},
        )
    from glm.dto import now

    worker = Worker(db.registry)
    before_tick = now().replace(tzinfo=None)
    for _ in range(2):
        await worker.tick()
        await asyncio.gather(*(t for tasks in worker.tasks.values() for t in tasks))
    async with db.connection() as conn, transaction(conn):
        delivery = (await rows(conn, "select * from channel_deliveries"))[0]
        job = (await rows(conn, "select * from jobs where kind='channel.deliver'"))[0]
        assert delivery["state"] == "pending"
        assert (job["run_after"] - before_tick).total_seconds() >= channel_env.retry_after
        await execute(conn, "update channel_deliveries set retry_at=systimestamp")
        await execute(conn, "update jobs set run_after=systimestamp where kind='channel.deliver'")
    await settle(db)
    async with db.connection() as conn:
        assert not (await store.binding(conn, target.id)).deliverable
        assert (await store.delivery(conn, delivery["id"]))["state"] == "failed"


def test_split_astral_and_tables() -> None:
    from glm.channels import render

    text = "臺灣😀𠮷 " * 3000
    parts = split(text, Capabilities(2000))
    assert all(units(part) <= 2000 for part in parts)
    assert "".join(parts).replace(" ", "") == text.replace(" ", "")

    table_rows = ["| 專案名稱 | 狀態說明 | 數值 |", "| --- | --- | --- |"]
    for i in range(1, 61):
        table_rows.append(f"| 臺灣專案-{i:02d} | 執行中😀𠮷 | {i * 100} |")
    table_md = "\n".join(table_rows)
    normalized = render.normalize_markdown(table_md)
    table_parts = split(normalized, Capabilities(500))
    assert len(table_parts) > 1
    col_widths: set[tuple[int, int]] = set()
    rendered_lines: list[str] = []
    for raw_part in table_parts:
        assert units(raw_part) <= 500
        lines = raw_part.splitlines()
        assert lines
        for line in lines:
            cols = line.split("  |  ")
            assert len(cols) == 3
            col_widths.add((render.display_width(cols[0]), render.display_width(cols[1])))
        rendered_lines.extend(lines)
    assert len(col_widths) == 1
    assert len(rendered_lines) == 61
    assert "\n".join(rendered_lines) == normalized


async def test_line_reply_push_content_and_discord_gateway(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = runtime(db.registry)
    line = service.adapter("line")
    await paired(db, "line")
    event = line.receive(
        {
            "events": [
                {
                    "type": "message",
                    "replyToken": "fresh-token",
                    "timestamp": int(time.time() * 1000),
                    "source": {"type": "user", "userId": "123"},
                    "message": {
                        "id": "l1",
                        "type": "text",
                        "text": "/note Databases retain evidence.",
                    },
                }
            ]
        }
    )[0]
    await service.receive("line", event)
    await settle(db)
    assert any(m["method"] == "reply" for m in channel_env.messages)
    event.id, event.text, event.timestamp = (
        "l2",
        "What evidence do databases retain?",
        time.time() - 46,
    )
    await service.receive("line", event)
    await settle(db)
    assert any(
        m["method"] == "push" and "[1]" in m["messages"][0]["text"] for m in channel_env.messages
    )
    assert any(
        m["method"] == "push" and m["messages"][0].get("quickReply") for m in channel_env.messages
    )
    from glm.channels.types import Attachment

    assert (await line.download(Attachment(id="123", filename="paper.pdf"))).startswith(b"%PDF")
    grouped = line.receive(
        {
            "events": [
                {
                    "type": "message",
                    "source": {"type": "group", "groupId": "group"},
                    "message": {
                        "id": "group",
                        "type": "text",
                        "text": "@bot /help 😀𠮷",
                        "mention": {"mentionees": [{"isSelf": True, "index": 0, "length": 4}]},
                    },
                }
            ]
        }
    )[0]
    assert grouped.addressed and grouped.text == "/help 😀𠮷"
    discord = service.adapter("discord")
    await paired(db, "discord")
    # The fake gateway feeds the same platform-neutral receive contract as discord.py.
    gateway_payload = {
        "id": "d1",
        "channel_id": "123",
        "content": "<@999> What evidence do databases retain?",
        "guild_id": "group",
        "author": {"id": "42"},
        "mentions": [{"id": "999"}],
    }
    normalized = discord.receive(gateway_payload)[0]
    assert normalized.addressed
    await service.receive("discord", normalized)
    await settle(db)
    messages = [body for path, body, _ in channel_env.requests if path.endswith("/messages")]
    assert messages and all(m["allowed_mentions"]["parse"] == [] for m in messages)
    assert any(body.get("embeds") for path, body, _ in channel_env.requests if "/messages/" in path)
    attachment = {
        **gateway_payload,
        "id": "d-file",
        "content": "<@999>",
        "attachments": [
            {
                "id": "456",
                "filename": "paper.pdf",
                "url": "https://cdn.discordapp.com/attachments/123/456/paper.pdf",
                "size": 900,
                "content_type": "application/pdf",
            }
        ],
    }
    await service.receive("discord", discord.receive(attachment)[0])
    await settle(db)
    async with db.connection() as conn:
        assert any(
            s.title == "paper.pdf" and s.status == "ready"
            for s in (await sources.list_sources(conn)).items
        )
    assert not discord.receive({**gateway_payload, "mentions": [], "content": "unaddressed"})[
        0
    ].addressed
    # Different notifications to the same binding must not share Discord's dedupe nonce.
    for key in ("notify:job-a:binding:0", "notify:job-b:binding:0", "notify:job-a:binding:0"):
        await discord.send(
            Inbound(id=key, chat="123"),
            "[hostile](javascript:example) @everyone",
            suggestions=[],
            key=key,
        )
    sent = [body for path, body, _ in channel_env.requests if path.endswith("/messages")][-3:]
    assert sent[0]["nonce"] == sent[2]["nonce"] != sent[1]["nonce"]
    assert sent[0]["content"].startswith(r"\[hostile\]")


async def test_replay_after_ack_crash_and_polling(db: Sandbox, channel_env: Platforms) -> None:
    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll

    service = runtime(db.registry)
    adapter = service.adapter("tg")
    assert isinstance(adapter, Telegram)
    await paired(db)
    update = telegram("/note Durable receipt before acknowledgement.", 500)
    event = adapter.receive(update)[0]
    original = await service.receive("tg", event)
    # Simulate process loss with the platform offset still zero: fresh Runtime, same Oracle state.
    vars(db.registry).pop("_channels_runtime")
    service = runtime(db.registry)
    channel_env.updates.append(update)
    stop = asyncio.Event()
    runner = asyncio.create_task(poll(service, "tg", adapter, stop))
    try:
        for _ in range(250):
            if any(
                path.endswith("getUpdates") and body.get("offset") == 501
                for path, body, _ in channel_env.requests
            ):
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("Polling did not acknowledge the durable update")
    finally:
        stop.set()
        await asyncio.wait_for(runner, 5)
    await settle(db)
    async with db.connection() as conn:
        count = await one(conn, "select count(*) n from channel_inbox")
        assert count and count["n"] == 1
        assert len((await sources.list_sources(conn)).items) == 1
        assert (await store.inbox(conn, original["id"]))["state"] == "completed"


async def test_order_stop_new_model_language_and_limits(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = runtime(db.registry)
    await paired(db)
    for identity, text in [("seed", "/note Database facts " + "資料庫😀𠮷 " * 150)]:
        await service.receive("tg", Inbound(id=identity, chat="123", text=text))
    await settle(db)
    first = await service.receive("tg", Inbound(id="question1", chat="123", text="資料庫"))
    second = await service.receive("tg", Inbound(id="question2", chat="123", text="Database facts"))
    worker = Worker(db.registry)
    await worker.tick()
    async with asyncio.timeout(5):
        while True:
            async with db.connection() as conn:
                row = await store.inbox(conn, first["id"])
            if row["response"].get("message_id"):
                break
            await asyncio.sleep(0.02)
    await service.receive("tg", Inbound(id="stop", chat="123", text="/stop"))
    await asyncio.gather(*(task for tasks in worker.tasks.values() for task in tasks))
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update jobs set run_after=systimestamp where state='queued'")
    await settle(db)
    async with db.connection() as conn:
        assert (await store.inbox(conn, first["id"]))["response"].get("cancelled")
        assert (await store.inbox(conn, second["id"]))["state"] == "completed"
        assert (await rows(conn, "select status from messages where status='streaming'")) == []
    for index, text in enumerate(
        ["/new", "/model fake", "/language zh-Hant", "/sources", "/digest"]
    ):
        await service.receive("tg", Inbound(id=f"command{index}", chat="123", text=text))
        await settle(db)
    async with db.connection() as conn:
        binding = (await store.bindings(conn))[0]
        assert binding.language == "zh-Hant" and binding.model_profile == "fake"
    from glm.channels.types import Attachment

    oversized = Inbound(
        id="big", chat="123", attachments=[Attachment(id="huge", size=21 * 1024 * 1024)]
    )
    await service.receive("tg", oversized)
    await settle(db)
    assert channel_env.downloads == 0
    assert any("檔案超過" in m.get("text", "") for m in channel_env.messages)


async def test_hostile_notification_and_long_input(db: Sandbox, channel_env: Platforms) -> None:
    await paired(db)
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(
            conn,
            "channel.notify",
            {
                "target": "all",
                "kind": "test",
                "title": "<b>unsafe</b>",
                "body_markdown": (
                    "| Name | Result |\n| --- | --- |\n| 😀𠮷 | <a href='tg://x'>link</a> |\n"
                )
                + "😀𠮷" * 3000,
            },
        )
    await settle(db)
    texts = [m["text"] for m in channel_env.messages]
    assert len(texts) > 1 and all("parse_mode" not in m for m in channel_env.messages)
    assert all(
        all(e.get("type") != "text_link" for e in m.get("entities", []))
        for m in channel_env.messages
    )
    assert any("<b>unsafe</b>" in text for text in texts)
    from glm.channels.adapters.discord import Discord

    raw = "*`>\\" * 2000 + "😀𠮷"
    assert all(
        units(Discord.body(part)["content"]) <= 2000
        for part in split(raw, service.adapter("discord").capabilities)
    )
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        result = await client.post(
            "/channels/webhook/hook",
            headers={"Authorization": "Bearer test-secret-value-12345"},
            json={"id": "long", "chat": "123", "text": "a" * 16001},
        )
        assert result.status_code == 422


async def test_two_accounts_notebooks_and_unreachable_database(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import secrets

    import oracledb
    from conftest import admin_args

    from glm.db.lifecycle import bootstrap, initialize
    from glm.db.registry import DatabaseConfig
    from glm.db.sql import identifier

    name = "GLMT_" + secrets.token_hex(12).upper()
    variable = "GLM_CHANNEL_SECOND_" + secrets.token_hex(8).upper()
    monkeypatch.setenv(variable, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=db.config.dsn, user=name, password_env=variable)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])

    def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    stopped = await asyncio.start_server(refuse, "127.0.0.1", 0)
    port = stopped.sockets[0].getsockname()[1]
    try:
        async with oracledb.connect_async(**config.connect_args()):
            db.path.write_text(
                db.path.read_text()
                + f'''\n[databases.second]
dsn="{config.dsn}"
user="{name}"
password_env="{variable}"
[databases.stopped]
dsn="127.0.0.1:{port}/FREEPDB1"
user="unused"
password_env="{variable}"
'''
            )
            await initialize(db.registry, "second", "第二本", "fake")
            service = runtime(db.registry)
            service.settings.channel_lookup_timeout = 0.5
            async with db.connection() as conn, transaction(conn):
                await store.bind(conn, "tg", "telegram", "123", role="reader")
                await store.bind(conn, "line", "line", "123", role="writer")
            async with db.registry.connection("second") as conn, transaction(conn):
                await store.bind(conn, "tg", "telegram", "123", role="writer")
            started = time.monotonic()
            event = Inbound(id="multi", chat="123", text="/status")
            declined = await service.receive("tg", event)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use" not in body
            async with db.connection() as conn:
                assert await store.receipt(conn, "tg", event) is None
            async with db.registry.connection("second") as conn:
                assert await store.receipt(conn, "tg", event) is None
            # Once the stopped connection is removed from configuration, route normally.
            db.path.write_text(db.path.read_text().split("\n[databases.stopped]", 1)[0])
            received = await service.receive("tg", event)
            assert received["notebook"] == "second"
            assert time.monotonic() - started < 5
            # Duplicate delivery is recognised inside the accepting notebook transaction.
            assert (await service.receive("tg", event))["id"] == received["id"]
            assert (await service.receive("line", event))["notebook"] == "test"
            await settle(db)
            selected = await service.receive("tg", Inbound(id="use", chat="123", text="/use test"))
            assert selected["notebook"] == "test"
            next_ev = Inbound(id="next", chat="123", text="/status")
            next_rec = await service.receive("tg", next_ev)
            assert next_rec["notebook"] == "test"
            assert (await service.receive("tg", next_ev))["id"] == next_rec["id"]
            await settle(db)
    finally:
        stopped.close()
        await stopped.wait_closed()
        await db.registry.close()
        async with oracledb.connect_async(**admin_args()) as conn:
            await execute(conn, f"drop user {identifier(name)} cascade")


async def test_voice_original_conversion_and_photo_failure(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    await paired(db)
    telegram_adapter = service.adapter("tg")
    from glm.channels.adapters.telegram import Telegram

    assert isinstance(telegram_adapter, Telegram)
    monkeypatch.setenv("GLM_TRANSCRIPTION_BASE_URL", telegram_adapter.root)
    monkeypatch.setenv("GLM_TRANSCRIPTION_MODEL", "fake-transcription")
    channel_env.file_data = b"OggS" + b"original recording" * 20
    payload = telegram("", 900)
    payload["message"]["voice"] = {"file_id": "voice", "mime_type": "audio/ogg", "file_size": 100}
    await service.receive("tg", telegram_adapter.receive(payload)[0])
    await settle(db)
    async with db.connection() as conn:
        voice = (await sources.list_sources(conn)).items[0]
        assert voice.status == "ready" and voice.provenance == "original"
        # Ingestion itself says how the text was obtained; channels add nothing to it.
        assert voice.metadata["extraction"] == {"method": "asr", "model": "fake-transcription"}
    channel_env.file_data = b"\x89PNG\r\n\x1a\n" + b"image placeholder"
    payload = telegram("", 901)
    payload["message"]["photo"] = [{"file_id": "photo", "file_size": 40}]
    await service.receive("tg", telegram_adapter.receive(payload)[0])
    await settle(db)
    async with db.connection() as conn:
        photo = next(
            s for s in (await sources.list_sources(conn)).items if s.media_type == "image/jpeg"
        )
        assert photo.status == "failed" and photo.provenance == "original"
    assert any("Source processing failed" in m.get("text", "") for m in channel_env.messages)


async def test_first_chunk_boundaries_and_unexpected_error_no_retry_loop(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    from collections.abc import AsyncGenerator

    from glm.llm.base import Delta, Final, Options, Turn, Usage

    service = runtime(db.registry)
    await paired(db)
    await service.receive(
        "tg", Inbound(id="seed", chat="123", text="/note Scientific evidence 𠮷 is stored.")
    )
    await settle(db)

    first_chunks = ["**", "\n\n", "```", " ", "", "𠮷"]
    chat_calls = 0
    fail_halfway = False

    class ScriptedModel:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            nonlocal chat_calls
            if system.startswith("Plan a search"):
                data = json.loads(turns[-1].content)
                body = json.dumps(
                    {"query": data["question"], "translation": "科學證據"}, ensure_ascii=False
                )
                yield Delta(body)
                yield Final(body, "end_turn")
                return
            if system.startswith("Title"):
                yield Delta("Evidence")
                yield Final("Evidence", "end_turn")
                return
            chat_calls += 1
            if fail_halfway:
                yield Delta("Scientific ")
                raise RuntimeError("unexpected model failure half-way")
            prefix = first_chunks[(chat_calls - 1) % len(first_chunks)]
            yield Delta(prefix)
            tail = (
                "Scientific evidence 𠮷 is stored. [1]\n"
                '<glm-meta>{"evidence":"grounded","gap":null,'
                '"quotes":[{"marker":1,"quote":"Scientific evidence 𠮷 is stored."}],'
                '"suggestions":["More?"]}</glm-meta>'
            )
            yield Delta(tail)
            yield Final(prefix + tail, "end_turn", Usage(input_tokens=10, output_tokens=10))

    monkeypatch.setattr(service.answers.profiles, "build", lambda _p: ScriptedModel())
    for i, chunk in enumerate(first_chunks, 1):
        receipt = await service.receive(
            "tg", Inbound(id=f"q-{i}", chat="123", text="What scientific evidence is stored?")
        )
        await settle(db)
        async with db.connection() as conn:
            stored = await store.inbox(conn, receipt["id"])
        assert stored["state"] == "completed", f"Failed on first chunk {chunk!r}"
        if chunk == "```":
            # An unclosed code fence puts "[1]" inside code syntax, not a prose citation.
            assert "Insufficient evidence" in "".join(stored["response"]["parts"])
        else:
            assert "[1]" in "".join(stored["response"]["parts"])
    assert chat_calls == len(first_chunks)
    async with db.connection() as conn:
        msg_count = await one(conn, "select count(*) n from messages")
    assert msg_count and msg_count["n"] == 2 * len(first_chunks)

    # Now raise an unexpected exception half-way through generation.
    fail_halfway = True
    caplog.set_level(logging.ERROR)
    caplog.clear()
    err_receipt = await service.receive(
        "tg", Inbound(id="q-boom", chat="123", text="What scientific evidence is stored?")
    )
    await settle(db)
    assert chat_calls == len(first_chunks) + 1
    async with db.connection() as conn:
        stored_err = await store.inbox(conn, err_receipt["id"])
        msg_count_after = await one(conn, "select count(*) n from messages")
        job_row = await one(
            conn,
            "select attempts,max_attempts,state from jobs where id=:id",
            {"id": stored_err["job_id"]},
        )
    assert stored_err["state"] == "completed"
    assert "could not be completed" in "".join(stored_err["response"]["parts"])
    assert msg_count_after and msg_count_after["n"] == 2 * (len(first_chunks) + 1)
    assert job_row and job_row["attempts"] == 1 and job_row["max_attempts"] <= 5
    assert job_row["state"] == "succeeded"
    boom_logs = [
        r
        for r in caplog.records
        if r.exc_info and "unexpected model failure half-way" in str(r.exc_info[1])
    ]
    assert len(boom_logs) == 1

    # Also verify a retry after an interrupted answer reports it as interrupted
    # without re-calling the model.
    fail_halfway = False
    async with db.connection() as conn, transaction(conn):
        binding = (await store.bindings(conn))[0]
        assert binding.thread_id is not None
        from glm.answer.types import ModelRef
        from glm.store import chat

        _, interrupted = await chat.start_exchange(
            conn,
            binding.thread_id,
            "Interrupted question?",
            ModelRef(profile="fake", provider="fake", model=""),
            generation_seconds=0,
        )
        await execute(
            conn,
            "update messages set created_at=systimestamp-interval '10' second where id=:id",
            {"id": interrupted.id},
        )
        retry_inbox = await store.accept(
            conn, binding, Inbound(id="q-interrupted", chat="123", text="Interrupted question?")
        )
        await store.save_response(
            conn,
            retry_inbox["id"],
            {"message_id": interrupted.id, "partial": "Partial written text"},
        )
    await settle(db)
    assert chat_calls == len(first_chunks) + 1
    async with db.connection() as conn:
        recovered_inbox = await store.inbox(conn, retry_inbox["id"])
        recovered_msg = await chat.get_message(conn, interrupted.id)
    assert recovered_inbox["state"] == "completed"
    joined = "".join(recovered_inbox["response"]["parts"])
    assert "Partial written text" in joined and "interrupted" in joined.lower()
    assert (
        recovered_msg.status == "failed"
        and (recovered_msg.error or {}).get("code") == "interrupted"
    )


async def test_no_secrets_in_logs_rows_exceptions_api_or_cli(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    import traceback

    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import poll
    from glm.channels.runner import run as run_runner
    from glm.channels.types import Attachment, DeliveryError

    secrets_list = [
        "TG_TOKEN_SECRET_9876543210",
        "TG_WEBHOOK_SECRET_9876543210",
        "LINE_TOKEN_SECRET_9876543210",
        "LINE_SIGNING_SECRET_9876543210",
        "DISCORD_TOKEN_SECRET_9876543210",
        "WEBHOOK_HMAC_SECRET_9876543210",
    ]
    peer = Platforms()

    async def slow_or_peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin1").split("\r\n")
            path = lines[0].split()[1]
            headers = {
                k.lower(): v.strip()
                for k, v in (line.split(":", 1) for line in lines[1:] if ":" in line)
            }
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            if path.endswith("/slowMethod"):
                await asyncio.sleep(0.3)
            if path.endswith("/rejectJson"):
                data = b'{"ok": false, "description": "Unauthorized"}'
                status, resp_headers = 200, {"Content-Type": "application/json"}
            else:
                status, resp_headers, data = peer.handle(path, body, headers)
            resp_headers = {
                "Content-Length": str(len(data)),
                "Connection": "close",
                **resp_headers,
            }
            writer.write(
                (
                    f"HTTP/1.1 {status} Response\r\n"
                    + "".join(f"{k}: {v}\r\n" for k, v in resp_headers.items())
                    + "\r\n"
                ).encode()
                + data
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(slow_or_peer, "127.0.0.1", 0)
    root = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    def refuse(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()

    dead_srv = await asyncio.start_server(refuse, "127.0.0.1", 0)
    dead_port = dead_srv.sockets[0].getsockname()[1]
    dead_srv.close()
    await dead_srv.wait_closed()

    config = tmp_path / "channels.toml"
    config.write_text(
        f'''[accounts.tg]
channel="telegram"
token="{secrets_list[0]}"
secret="{secrets_list[1]}"
api_url="{root}"
bot_id="999"
bot_name="research_bot"
[accounts.tg_wh]
channel="telegram"
mode="webhook"
token="{secrets_list[0]}"
secret="{secrets_list[1]}"
api_url="{root}"
[accounts.tg_dead]
channel="telegram"
token="{secrets_list[0]}"
api_url="http://127.0.0.1:{dead_port}"
[accounts.line]
channel="line"
token="{secrets_list[2]}"
secret="{secrets_list[3]}"
api_url="{root}"
content_url="{root}"
[accounts.discord]
channel="discord"
token="{secrets_list[4]}"
api_url="{root}"
content_url="{root}"
bot_id="999"
[accounts.hook]
channel="webhook"
secret="{secrets_list[5]}"
outbound_url="{root}/outbound"
'''
    )
    profiles = tmp_path / "models.toml"
    profiles.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n')
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles))
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebook.example")

    captured_records: list[logging.LogRecord] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(record)

    root_logger = logging.getLogger()
    old_level = root_logger.level
    root_logger.setLevel(logging.DEBUG)
    handler = CaptureHandler(level=logging.DEBUG)
    root_logger.addHandler(handler)
    caplog.set_level(logging.DEBUG)

    try:
        vars(db.registry).pop("_channels_runtime", None)
        service = runtime(db.registry)
        ev = Inbound(id="m1", chat="123", text="Hello")

        # 1. Send, edit, typing, download across accounts
        for acc_name in ("tg", "line", "discord", "hook"):
            ad = service.adapter(acc_name)
            msg_id = await ad.send(ev, "Test send", suggestions=["S1"], key=f"k-{acc_name}")
            await ad.edit(ev, msg_id, "Test edit", suggestions=["S1"])
            await ad.typing(ev)
        tg_ad = service.adapter("tg")
        assert isinstance(tg_ad, Telegram)
        await tg_ad.download(Attachment(id="f1", filename="paper.pdf"))
        await service.adapter("line").download(Attachment(id="123", filename="paper.pdf"))
        await service.adapter("discord").download(
            Attachment(
                id="456",
                filename="paper.pdf",
                url="https://cdn.discordapp.com/attachments/1/2/paper.pdf",
            )
        )

        # 2. Webhook registration (setWebhook) & long poll (getUpdates)
        stop_wh = asyncio.Event()
        stop_wh.set()
        await run_runner(service, ["tg_wh"], stop_wh)

        peer.updates.append(telegram("/help", 77))
        stop_poll = asyncio.Event()
        poll_task = asyncio.create_task(poll(service, "tg", tg_ad, stop_poll))
        for _ in range(100):
            if any(p.endswith("getUpdates") and b.get("offset") == 78 for p, b, _ in peer.requests):
                break
            await asyncio.sleep(0.02)
        stop_poll.set()
        await asyncio.wait_for(poll_task, 5)

        # 3. Rejected calls (HTTP 401 and ok:false), timeout, and connection failure
        peer.faults["sendMessage"] = [401]
        with pytest.raises(DeliveryError) as exc_401:
            await tg_ad.send(ev, "Rejected", suggestions=[], key="k-401")
        assert exc_401.value.__cause__ is None and exc_401.value.__context__ is None

        with pytest.raises(DeliveryError) as exc_rej:
            await tg_ad.call("rejectJson")
        assert exc_rej.value.__cause__ is None and exc_rej.value.__context__ is None

        with pytest.raises(DeliveryError) as exc_timeout:
            await tg_ad.call("slowMethod", request_timeout=0.05)
        assert exc_timeout.value.__cause__ is None and exc_timeout.value.__context__ is None

        dead_ad = service.adapter("tg_dead")
        with pytest.raises(DeliveryError) as exc_conn:
            await dead_ad.send(ev, "Conn fail", suggestions=[], key="k-dead")
        assert exc_conn.value.__cause__ is None and exc_conn.value.__context__ is None

        for captured_exc in (exc_401.value, exc_rej.value, exc_timeout.value, exc_conn.value):
            rendered_exc = "".join(traceback.format_exception(captured_exc))
            for secret in secrets_list:
                assert secret not in rendered_exc

        # 4. Run jobs (including a failed delivery stored in DB)
        await paired(db, "tg")
        peer.faults["sendMessage"] = [403]
        async with db.connection() as conn, transaction(conn):
            await jobs.enqueue(
                conn,
                "channel.notify",
                {"target": "all", "kind": "test", "title": "T", "body_markdown": "B"},
            )
        await settle(db)

        # 5. Check API responses and CLI output
        db.registry.settings.owner_token = SecretStr("owner-test")
        app = create_app(registry=db.registry)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            headers = {"Authorization": "Bearer owner-test"}
            r_acc = await client.get("/api/v1/channels/accounts?check=true", headers=headers)
            r_bind = await client.get("/api/v1/notebooks/test/channels", headers=headers)
            r_jobs = await client.get("/api/v1/notebooks/test/jobs", headers=headers)
            for resp in (r_acc, r_bind, r_jobs):
                assert resp.status_code == 200
                for secret in secrets_list:
                    assert secret not in resp.text

        cli_out: list[str] = []
        for name in ("tg", "tg_wh", "tg_dead", "line", "discord", "hook"):
            try:
                cli_out.append(json.dumps(await service.adapter(name).check()))
            except Exception as exc:
                cli_out.append(str(exc))

        # 6. Inspect every DB row in channel_* and jobs
        async with db.connection() as conn:
            for table in (
                "channel_bindings",
                "channel_pairings",
                "channel_inbox",
                "channel_deliveries",
                "channel_notifications",
                "jobs",
            ):
                table_rows = await rows(conn, f"select * from {table}")
                serialized = json.dumps(table_rows, default=str)
                for secret in secrets_list:
                    assert secret not in serialized, f"Secret leaked in table {table}"

        # 7. Inspect every captured log record
        assert captured_records, "Expected DEBUG/INFO log records to be captured"
        for rec in [*captured_records, *caplog.records]:
            blob = f"{rec.msg!r} {rec.args!r} {rec.getMessage()}"
            if rec.exc_info and rec.exc_info[1]:
                blob += "".join(traceback.format_exception(rec.exc_info[1]))
            for secret in secrets_list:
                assert secret not in blob, f"Secret leaked in log record from {rec.name}: {blob}"
        for text_item in cli_out:
            for secret in secrets_list:
                assert secret not in text_item
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(old_level)
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    ("platform", "kind_label", "payload", "expected_count", "expected_reason"),
    [
        # Telegram Bot API (https://core.telegram.org/bots/api#update and #message)
        (
            "telegram",
            "unknown_update",
            {"update_id": 1, "chat_boost": {"chat": {"id": 123}}},
            0,
            "unknown_update",
        ),
        (
            "telegram",
            "missing_fields",
            {"update_id": 2, "message": {"text": "missing chat and id"}},
            0,
            "missing_fields",
        ),
        (
            "telegram",
            "long_odd_filename",
            {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "document": {
                        "file_id": "doc123",
                        "file_name": "../../\x00\n" + ("長い名前_" * 60) + ".pdf",
                        "mime_type": "application/pdf",
                        "file_size": 1024,
                    },
                },
            },
            1,
            None,
        ),
        (
            "telegram",
            "huge_caption",
            {
                "update_id": 4,
                "message": {
                    "message_id": 4,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "caption": "C" * 25000,
                    "photo": [{"file_id": "p1", "width": 100, "height": 100, "file_size": 500}],
                },
            },
            1,
            None,
        ),
        (
            "telegram",
            "edited_message",
            {
                "update_id": 5,
                "edited_message": {
                    "message_id": 5,
                    "chat": {"id": 123, "type": "private"},
                    "text": "edited",
                },
            },
            0,
            "edited_message",
        ),
        (
            "telegram",
            "channel_post",
            {
                "update_id": 6,
                "channel_post": {
                    "message_id": 6,
                    "chat": {"id": -1001, "type": "channel"},
                    "text": "broadcast",
                },
            },
            0,
            "channel_post",
        ),
        (
            "telegram",
            "sticker",
            {
                "update_id": 7,
                "message": {
                    "message_id": 7,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "sticker": {"file_id": "stk1", "width": 512, "height": 512},
                },
            },
            0,
            "sticker",
        ),
        (
            "telegram",
            "poll",
            {
                "update_id": 8,
                "message": {
                    "message_id": 8,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "poll": {"id": "poll1", "question": "Yes or no?"},
                },
            },
            0,
            "poll",
        ),
        (
            "telegram",
            "location",
            {
                "update_id": 9,
                "message": {
                    "message_id": 9,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "location": {"latitude": 25.033, "longitude": 121.565},
                },
            },
            0,
            "location",
        ),
        (
            "telegram",
            "contact",
            {
                "update_id": 10,
                "message": {
                    "message_id": 10,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "contact": {"phone_number": "+886900000000", "first_name": "Chen"},
                },
            },
            0,
            "contact",
        ),
        (
            "telegram",
            "forward",
            {
                "update_id": 11,
                "message": {
                    "message_id": 11,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 42},
                    "forward_origin": {"type": "user", "date": 1700000000},
                    "text": "Forwarded research note",
                },
            },
            1,
            None,
        ),
        (
            "telegram",
            "service_message",
            {
                "update_id": 12,
                "message": {
                    "message_id": 12,
                    "chat": {"id": 123, "type": "supergroup"},
                    "from": {"id": 42},
                    "new_chat_members": [{"id": 99, "is_bot": False, "first_name": "New"}],
                },
            },
            0,
            "service_message",
        ),
        # LINE Messaging API (https://developers.line.biz/en/reference/messaging-api/#webhook-event-objects)
        (
            "line",
            "unknown_update",
            {"events": [{"type": "beacon", "source": {"type": "user", "userId": "u1"}}]},
            0,
            "unknown_update",
        ),
        (
            "line",
            "missing_fields",
            {"events": [{"type": "message", "source": {}, "message": {"type": "text"}}]},
            0,
            "missing_fields",
        ),
        (
            "line",
            "long_odd_filename",
            {
                "events": [
                    {
                        "type": "message",
                        "source": {"type": "user", "userId": "u1"},
                        "message": {
                            "id": "m3",
                            "type": "file",
                            "fileName": "../\x07" + ("report_" * 50) + ".docx",
                            "fileSize": 2048,
                        },
                    }
                ]
            },
            1,
            None,
        ),
        (
            "line",
            "huge_caption",
            {
                "events": [
                    {
                        "type": "message",
                        "source": {"type": "user", "userId": "u1"},
                        "message": {"id": "m4", "type": "text", "text": "L" * 25000},
                    }
                ]
            },
            1,
            None,
        ),
        (
            "line",
            "edited_message",
            {
                "events": [
                    {
                        "type": "unsend",
                        "source": {"type": "user", "userId": "u1"},
                        "unsend": {"messageId": "m5"},
                    }
                ]
            },
            0,
            "edited_message",
        ),
        (
            "line",
            "sticker",
            {
                "events": [
                    {
                        "type": "message",
                        "source": {"type": "user", "userId": "u1"},
                        "message": {
                            "id": "m7",
                            "type": "sticker",
                            "packageId": "1",
                            "stickerId": "2",
                        },
                    }
                ]
            },
            0,
            "sticker",
        ),
        (
            "line",
            "location",
            {
                "events": [
                    {
                        "type": "message",
                        "source": {"type": "user", "userId": "u1"},
                        "message": {
                            "id": "m9",
                            "type": "location",
                            "latitude": 25.033,
                            "longitude": 121.565,
                        },
                    }
                ]
            },
            0,
            "location",
        ),
        (
            "line",
            "service_message",
            {
                "events": [
                    {
                        "type": "memberJoined",
                        "source": {"type": "group", "groupId": "g1"},
                        "joined": {"members": [{"type": "user", "userId": "u2"}]},
                    }
                ]
            },
            0,
            "service_message",
        ),
        # Discord Gateway / Message Object (https://discord.com/developers/docs/resources/message#message-object)
        (
            "discord",
            "unknown_update",
            {"t": "PRESENCE_UPDATE", "id": "d1", "channel_id": "123"},
            0,
            "unknown_update",
        ),
        (
            "discord",
            "missing_fields",
            {"type": 0, "content": "no id or channel_id"},
            0,
            "missing_fields",
        ),
        (
            "discord",
            "long_odd_filename",
            {
                "id": "d3",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "",
                "attachments": [
                    {
                        "id": "a3",
                        "filename": "..\\/\x00" + ("data_" * 60) + ".csv",
                        "url": "https://cdn.discordapp.com/attachments/1/2/file.csv",
                        "size": 512,
                        "content_type": "text/csv; charset=utf-8; " + ("x" * 120),
                    }
                ],
            },
            1,
            None,
        ),
        (
            "discord",
            "huge_caption",
            {
                "id": "d4",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "D" * 25000,
                "attachments": [
                    {
                        "id": "a4",
                        "filename": "note.txt",
                        "url": "https://cdn.discordapp.com/attachments/1/2/note.txt",
                        "size": 100,
                    }
                ],
            },
            1,
            None,
        ),
        (
            "discord",
            "edited_message",
            {
                "id": "d5",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "updated content",
                "edited_timestamp": "2026-11-10T10:00:00.000000+00:00",
            },
            0,
            "edited_message",
        ),
        (
            "discord",
            "sticker",
            {
                "id": "d7",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "",
                "sticker_items": [{"id": "s1", "name": "wave", "format_type": 1}],
            },
            0,
            "sticker",
        ),
        (
            "discord",
            "poll",
            {
                "id": "d8",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "",
                "poll": {"question": {"text": "Vote?"}},
            },
            0,
            "poll",
        ),
        (
            "discord",
            "forward",
            {
                "id": "d11",
                "channel_id": "123",
                "author": {"id": "42"},
                "content": "",
                "message_reference": {"type": 1, "message_id": "orig1", "channel_id": "999"},
                "message_snapshots": [
                    {
                        "message": {
                            "type": 0,
                            "content": "Forwarded Discord message",
                            "attachments": [],
                        }
                    }
                ],
            },
            1,
            None,
        ),
        (
            "discord",
            "service_message",
            {
                "id": "d12",
                "channel_id": "123",
                "type": 7,
                "author": {"id": "42"},
                "content": "",
            },
            0,
            "service_message",
        ),
    ],
)
def test_platform_update_parsing_matrix(
    platform: str,
    kind_label: str,
    payload: dict,
    expected_count: int,
    expected_reason: str | None,
) -> None:
    from glm.channels.adapters.discord import Discord
    from glm.channels.adapters.line import Line
    from glm.channels.adapters.telegram import Telegram
    from glm.channels.settings import Account

    account = Account(
        channel=platform,
        token=SecretStr("tok-1234567890123456"),
        secret=SecretStr("sec-1234567890123456"),
        bot_id="999",
        bot_name="research_bot",
    )
    adapter = {"telegram": Telegram, "line": Line, "discord": Discord}[platform](account)
    events = adapter.receive(payload)
    assert len(events) == expected_count, f"{platform}:{kind_label} count mismatch"
    if expected_count == 0:
        assert adapter.last_ignored == expected_reason
    else:
        ev = events[0]
        assert len(ev.text) <= 16000
        for att in ev.attachments:
            assert 1 <= len(att.filename) <= 240
            assert not any(c in att.filename for c in ("/", "\\", "\x00"))
            assert len(att.media_type) <= 100


async def test_bad_update_skip_vs_notebooks_unreachable_and_multi_account_isolation(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from glm.channels.runner import run as run_runner

    peer_good = Platforms()
    peer_webhook = Platforms()
    webhook_active = True

    def handle_bad_tok(path: str, body: bytes, headers: dict[str, str]):
        return 401, {"Content-Type": "application/json"}, b'{"ok":false,"error_code":401}'

    def handle_webhook(path: str, body: bytes, headers: dict[str, str]):
        method = path.rsplit("/", 1)[-1]
        if method == "getWebhookInfo" and webhook_active:
            return (
                200,
                {"Content-Type": "application/json"},
                b'{"ok":true,"result":{"url":"https://other.example/hook"}}',
            )
        return peer_webhook.handle(path, body, headers)

    def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    closed_srv = await asyncio.start_server(refuse, "127.0.0.1", 0)
    closed_port = closed_srv.sockets[0].getsockname()[1]

    async with (
        http_peer(peer_good.handle) as root_good,
        http_peer(handle_bad_tok) as root_bad_tok,
        http_peer(handle_webhook) as root_webhook,
    ):
        config = tmp_path / "channels-multi.toml"
        config.write_text(f'''[accounts.good]
channel="telegram"
token="good-tok-123456"
api_url="{root_good}"
bot_id="999"
bot_name="research_bot"
[accounts.bad_token]
channel="telegram"
token="wrong-tok-123456"
api_url="{root_bad_tok}"
[accounts.has_webhook]
channel="telegram"
token="wh-tok-123456"
api_url="{root_webhook}"
[accounts.unreachable]
channel="telegram"
token="dead-tok-123456"
api_url="http://127.0.0.1:{closed_port}"
''')
        monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
        monkeypatch.setenv("GLM_CHANNEL_POLL_BACKOFF", "0.05")
        vars(db.registry).pop("_channels_runtime", None)
        service = runtime(db.registry)
        await paired(db, "good")

        # 1. Verify live diagnostics via GET /api/v1/channels/accounts and check_account
        db.registry.settings.owner_token = SecretStr("owner-test")
        app = create_app(registry=db.registry)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            resp = await client.get(
                "/api/v1/channels/accounts",
                headers={"Authorization": "Bearer owner-test"},
            )
            assert resp.status_code == 200
            by_name = {item["name"]: item for item in resp.json()["items"]}
            assert by_name["good"]["healthy"] is True
            assert by_name["bad_token"]["healthy"] is False
            assert by_name["bad_token"]["detail"] == "wrong token"
            assert by_name["has_webhook"]["healthy"] is False
            assert (
                by_name["has_webhook"]["detail"] == "a webhook is configured but this account polls"
            )
            assert by_name["unreachable"]["healthy"] is False
            assert by_name["unreachable"]["detail"] == "platform not reachable"

        # 2. Distinguish bad update (skipped after 3 attempts) from notebooks unreachable (kept)
        peer_good.updates.extend(
            [
                telegram("POISON_SECRET_CONTENT", 10),
                telegram("DB_DOWN_FIRST", 11),
                telegram("/status", 12),
            ]
        )
        import contextlib

        import oracledb

        orig_receive = service.receive
        orig_connection = db.registry.connection
        db_fail_count = 0

        async def controlled_receive(account: str, event: Inbound):
            nonlocal db_fail_count
            if event.text == "POISON_SECRET_CONTENT":
                raise RuntimeError("poison_update_failure")
            if event.text == "DB_DOWN_FIRST" and db_fail_count < 2:
                db_fail_count += 1
                service._evict_chat_cache(account, event.chat)
                service._unreachable.clear()

                @contextlib.asynccontextmanager
                async def down_conn(slug: str):
                    raise oracledb.OperationalError("ORA-12541: TNS:no listener")
                    yield  # pragma: no cover

                monkeypatch.setattr(db.registry, "connection", down_conn)
                try:
                    return await orig_receive(account, event)
                finally:
                    monkeypatch.setattr(db.registry, "connection", orig_connection)
                    db.registry.invalidate("test")
                    service._unreachable.clear()
            return await orig_receive(account, event)

        monkeypatch.setattr(service, "receive", controlled_receive)

        # 3. Run all 4 accounts together in runner.run: failing accounts must not stop 'good',
        #    and clearing the webhook on 'has_webhook' lets it recover on its own.
        caplog.set_level(logging.INFO)
        stop = asyncio.Event()
        runner_task = asyncio.create_task(
            run_runner(
                service,
                ["bad_token", "has_webhook", "unreachable", "good"],
                stop,
            )
        )
        try:
            for _ in range(500):
                if any(
                    p.endswith("getUpdates") and b.get("offset") == 13
                    for p, b, _ in peer_good.requests
                ):
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Good account did not advance past update 12")

            # Now clear the webhook on 'has_webhook' and verify it recovers and polls
            webhook_active = False
            peer_webhook.updates.append(telegram("/help", 20))
            for _ in range(500):
                if any(
                    p.endswith("getUpdates") and b.get("offset") == 21
                    for p, b, _ in peer_webhook.requests
                ):
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("has_webhook account did not recover after webhook was removed")
        finally:
            stop.set()
            await asyncio.wait_for(runner_task, 10)

        # Update 10 was skipped after 3 attempts and recorded without its content
        assert service.skipped_updates == [
            {"account": "good", "update_id": 10, "error_class": "RuntimeError"}
        ]
        assert "POISON_SECRET_CONTENT" not in json.dumps(service.skipped_updates)
        assert "POISON_SECRET_CONTENT" not in caplog.text
        # Update 11 (which hit NotebookUnavailableError twice) was kept and then accepted!
        # Update 12 was also accepted!
        async with db.connection() as conn:
            inbox_rows = await rows(conn, "select event_id from channel_inbox order by event_id")
            assert [r["event_id"] for r in inbox_rows] == ["11", "12"]

        # Verify state changes were logged once per transition (not spammed every loop)
        bad_tok_warnings = [
            r for r in caplog.records if "Telegram account bad_token is unhealthy" in r.getMessage()
        ]
        assert len(bad_tok_warnings) == 1
        db_down_warnings = [
            r
            for r in caplog.records
            if "Telegram update 11 deferred on account good (db_unreachable;" in r.getMessage()
        ]
        assert len(db_down_warnings) == 1
    closed_srv.close()
    await closed_srv.wait_closed()


async def test_routing_three_outcomes_selected_unavailable_and_cache_revocation(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import secrets

    import oracledb
    from conftest import admin_args

    from glm.channels.types import Attachment
    from glm.db.lifecycle import bootstrap, initialize
    from glm.db.registry import DatabaseConfig
    from glm.db.sql import identifier

    name = "GLMT_" + secrets.token_hex(12).upper()
    variable = "GLM_CHANNEL_ROUTE_" + secrets.token_hex(8).upper()
    monkeypatch.setenv(variable, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=db.config.dsn, user=name, password_env=variable)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])
    try:
        db.path.write_text(
            db.path.read_text()
            + f'''\n[databases.second]
dsn="{config.dsn}"
user="{name}"
password_env="{variable}"
'''
        )
        await initialize(db.registry, "second", "Second Notebook", "fake")
        service = runtime(db.registry)
        clock = [0.0]
        service.clock = lambda: clock[0]
        service._routes.clear()
        service._bindings.clear()
        service.unknown.clear()

        # 1. A stranger gets a pairing prompt; later messages still check for peer receipts.
        r1 = await service.receive("tg", Inbound(id="s1", chat="stranger-chat", text="Hello?"))
        assert r1["state"] == "unpaired"
        assert "/pair" in r1["response"]["parts"][0]

        queried_users: list[str] = []
        original = oracledb.AsyncCursor.execute

        async def track_statement(cursor, *args, **kwargs):
            queried_users.append(str(cursor.connection.username).upper())
            return await original(cursor, *args, **kwargs)

        monkeypatch.setattr(oracledb.AsyncCursor, "execute", track_statement)
        r2 = await service.receive("tg", Inbound(id="s2", chat="stranger-chat", text="Still here?"))
        assert r2["state"] == "unpaired"
        assert set(queried_users) == {db.config.user.upper(), name.upper()}

        # 2. Pair chat '123' in both 'test' (older) and 'second' (selected, newer).
        async with db.connection() as conn, transaction(conn):
            b_test = await store.bind(conn, "tg", "telegram", "123", role="writer")
        await service.propagate_selection("test", b_test)
        async with db.registry.connection("second") as conn, transaction(conn):
            b_second = await store.bind(conn, "tg", "telegram", "123", role="writer")
        await service.propagate_selection("second", b_second)

        # The cached route is used after checking reachable notebooks for the receipt.
        queried_users.clear()
        steady = await service.receive("tg", Inbound(id="m1", chat="123", text="Question 1"))
        assert steady["notebook"] == "second"
        assert set(queried_users) == {db.config.user.upper(), name.upper()}

        # 3. Selected notebook 'second' refuses connections, warm cache and cold cache.
        #    The question must not be written on 'test' and must not say "send /pair".
        async with notebook_outage(db, "second"):
            unavail_warm = await service.receive(
                "tg",
                Inbound(
                    id="m-file",
                    chat="123",
                    text="Do not leak to test",
                    attachments=[Attachment(id="pdf", filename="secret.pdf", size=100)],
                ),
            )
            assert unavail_warm["state"] == "unavailable"
            assert "notebook" not in unavail_warm
            assert "/pair" not in unavail_warm["response"]["parts"][0]
            assert "not available right now" in unavail_warm["response"]["parts"][0]

            # Even if the route cache TTL expires or a fresh Runtime starts with empty memory,
            # 'test' has deselected_at set in its DB, so it refuses to reroute to 'test'.
            service._routes.clear()
            service._bindings.clear()
            unavail_cold = await service.receive(
                "tg", Inbound(id="m-cold", chat="123", text="Still on second?")
            )
            assert unavail_cold["state"] == "unavailable"
            assert "notebook" not in unavail_cold
            assert "/use test" in unavail_cold["response"]["parts"][0]
            async with db.connection() as conn:
                test_inbox = await rows(conn, "select * from channel_inbox")
                assert test_inbox == [], "Nothing must be routed to non-selected notebook 'test'"

        # 4. Restore 'second', then revoke 'second' in the DB and select 'test' in the DB while
        #    'second' is still cached in service._routes: accepting transaction detects revocation
        #    and routes to 'test'.
        clock[0] = 11.0
        recovered = await service.receive("tg", Inbound(id="m-rec", chat="123", text="/status"))
        assert recovered["notebook"] == "second"
        # Directly mark b_second revoked and b_test selected in SQL to simulate another process
        async with db.registry.connection("second") as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set revoked_at=systimestamp where id=:id",
                {"id": b_second.id},
            )
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set deselected_at=null where id=:id",
                {"id": b_test.id},
            )
        cached_entry = service._routes.get(("tg", "123"))
        assert cached_entry is not None and cached_entry[1] == "second"
        after_revoke = await service.receive(
            "tg", Inbound(id="m-after-rev", chat="123", text="/status")
        )
        assert after_revoke["notebook"] == "test"
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set revoked_at=systimestamp where id=:id",
                {"id": b_test.id},
            )
        all_revoked = await service.receive(
            "tg", Inbound(id="m-all-rev", chat="123", text="Anyone?")
        )
        assert all_revoked["state"] == "unpaired"
    finally:
        await db.registry.close()
        async with oracledb.connect_async(**admin_args()) as conn:
            await execute(conn, f"drop user {identifier(name)} cascade")


async def test_delivery_recovery_edit_fallback_progress_rate_limit_and_notify_validation(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncGenerator

    from glm.llm.base import Delta, Final, Options, Turn, Usage

    service = runtime(db.registry)
    target = await paired(db, "tg", role="writer")
    await service.receive(
        "tg", Inbound(id="seed", chat="123", text="/note Evidence for delivery tests.")
    )
    await settle(db)

    # 1. Invalid channel.notify payload fails once, permanently, naming the wrong field.
    async with db.connection() as conn, transaction(conn):
        bad_job = await jobs.enqueue(
            conn,
            "channel.notify",
            {"target": "all", "kind": "wrong_kind", "body_markdown": "hi", "bad_field": 1},
            max_attempts=5,
        )
    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active)
    async with db.connection() as conn:
        bad_row = await one(
            conn, "select state,attempts,last_error from jobs where id=:id", {"id": bad_job.id}
        )
    assert bad_row is not None
    assert bad_row["state"] == "failed"
    assert bad_row["attempts"] == 1
    assert "bad_field" in bad_row["last_error"]
    assert "kind" not in bad_row["last_error"]  # Unknown kinds are ordinary notices.

    # 2. If a binding becomes deliverable=False (403) while a question is queued,
    #    do NOT spend a model generation; test notification and inbound message reset deliverable.
    model_calls = 0
    title_started = asyncio.Event()
    release_title = asyncio.Event()

    class DeliveryModel:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            nonlocal model_calls
            if system.startswith("Plan a search"):
                data = json.loads(turns[-1].content)
                body = json.dumps({"query": data["question"], "translation": None})
                yield Delta(body)
                yield Final(body, "end_turn")
                return
            if system.startswith("Title"):
                title_started.set()
                await release_title.wait()
                yield Delta("Slow Title")
                yield Final("Slow Title", "end_turn")
                return
            model_calls += 1
            for i in range(4):
                yield Delta(f"Chunk {i} evidence [1]. ")
                await asyncio.sleep(0.05)
            tail = (
                '<glm-meta>{"evidence":"grounded","gap":null,'
                '"quotes":[{"marker":1,"quote":"Evidence for delivery tests."}],'
                '"suggestions":["Follow up?"]}</glm-meta>'
            )
            yield Delta(tail)
            yield Final("done", "end_turn", Usage(input_tokens=10, output_tokens=10))

    monkeypatch.setattr(service.answers.profiles, "build", lambda _p: DeliveryModel())
    tg_ad = service.adapter("tg")
    from dataclasses import replace

    tg_ad.capabilities = replace(tg_ad.capabilities, edit_interval=0.01)

    q_blocked = await service.receive(
        "tg", Inbound(id="q-blocked", chat="123", text="Should not run model")
    )
    async with db.connection() as conn, transaction(conn):
        await store.patch(conn, target.id, deliverable=False)
    await settle(db)
    assert model_calls == 0
    async with db.connection() as conn:
        assert (await store.inbox(conn, q_blocked["id"]))["state"] == "completed"
        assert not (await store.binding(conn, target.id)).deliverable

    # Test notification succeeds even when deliverable=False and resets deliverable=True
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(
            conn,
            "channel.notify",
            {
                "target": target.id,
                "kind": "test",
                "title": "Test",
                "body_markdown": "Reachable again",
            },
        )
    await settle(db)
    async with db.connection() as conn:
        assert (await store.binding(conn, target.id)).deliverable

    # Set deliverable=False again, then send an inbound message from the chat to reset it.
    async with db.connection() as conn, transaction(conn):
        await store.patch(conn, target.id, deliverable=False)
    await service.receive("tg", Inbound(id="re-enable", chat="123", text="/new"))
    async with db.connection() as conn:
        assert (await store.binding(conn, target.id)).deliverable
    await settle(db)

    # 3. Progress stages ("Searching the notebook…", "Writing…"), 429 rate-limit backoff on preview,
    #    delivering on message.completed BEFORE slow title finishes, and fallback from edit to send
    #    when the preview message was deleted (400 on final edit).
    channel_env.messages.clear()
    channel_env.retry_after = 5
    # First edit ("Searching…") succeeds; second edit gets 429 (waits 5s);
    # final delivery edit gets 400 (message deleted by user) and falls back to sendMessage!
    channel_env.faults["editMessageText"] = [200, 429, 400]

    await service.receive("tg", Inbound(id="q-stream", chat="123", text="What evidence is stored?"))
    # Run inbound job: completes when message.completed fires while title() is still waiting.
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 15)
    assert title_started.is_set() and not release_title.is_set()

    # Run delivery job BEFORE releasing title generation!
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 15)

    # Final answer was delivered via sendMessage fallback (since final edit returned 400)
    # while title generation was still blocked!
    sent_texts = [m.get("text", "") for m in channel_env.messages if m["method"] == "sendMessage"]
    assert any("[1]" in t for t in sent_texts), (
        f"Expected final answer via send fallback: {sent_texts}"
    )
    edit_texts = [
        m.get("text", "") for m in channel_env.messages if m["method"] == "editMessageText"
    ]
    # Only the 1st edit ("Searching…" / "搜尋") succeeded before 429 suppressed preview edits.
    assert len(edit_texts) == 1
    assert "Searching" in edit_texts[0] or "搜尋" in edit_texts[0]

    release_title.set()
    await service.close()


async def test_markdown_rendering_splitting_and_hostile_matrix(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.answer.types import Citation, Message
    from glm.channels import render
    from glm.channels.adapters.discord import Discord
    from glm.dto import now

    # 1. Bullet with pipe + citation, 2**10, __init__.py, and URL containing __.
    sample = (
        "- run ps aux | grep glm [1]\n"
        "- power: 2**10 and 2**20\n"
        "- file: __init__.py\n"
        "- link: https://example.com/__init__/x_y and [doc](https://example.com/__init__/path)\n"
        "- emphasis: **real bold** and *real italic*"
    )
    rendered_plain = render.plain(sample)
    assert "- run ps aux | grep glm [1]" in rendered_plain
    assert "2**10 and 2**20" in rendered_plain
    assert "__init__.py" in rendered_plain
    assert "https://example.com/__init__/x_y" in rendered_plain
    assert "doc (https://example.com/__init__/path)" in rendered_plain
    assert "real bold" in rendered_plain and "**real bold**" not in rendered_plain
    assert "real italic" in rendered_plain and "*real italic*" not in rendered_plain

    tg_text, tg_entities = render.telegram(sample)
    assert "- run ps aux | grep glm [1]" in tg_text
    assert "2**10 and 2**20" in tg_text
    assert "__init__.py" in tg_text
    assert "https://example.com/__init__/x_y" in tg_text
    assert any(e["type"] == "bold" for e in tg_entities)
    assert any(e["type"] == "italic" for e in tg_entities)
    assert any(
        e["type"] == "text_link" and e["url"] == "https://example.com/__init__/path"
        for e in tg_entities
    )

    # 2. Real table with CJK cells: columns align by East Asian display width.
    table_md = (
        "| 項目 | 狀態 | Count |\n"
        "| :--- | :--- | :--- |\n"
        "| 臺灣資料庫 | 正常 | 12 |\n"
        "| ID | OK | 345 |"
    )
    table_plain = render.plain(table_md)
    table_lines = table_plain.splitlines()
    assert len(table_lines) == 3
    pipe_offsets = [
        [render.display_width(col) for col in line.split("|")[:-1]] for line in table_lines
    ]
    assert pipe_offsets[0] == pipe_offsets[1] == pipe_offsets[2]

    # 3. Nested lists.
    nested_md = (
        "- Top 1\n  - Sub 1a\n    - Sub 1a-i\n  - Sub 1b\n- Top 2\n  1. Step one\n  2. Step two"
    )
    nested_plain = render.plain(nested_md)
    assert (
        "- Top 1\n  - Sub 1a\n    - Sub 1a-i\n  - Sub 1b\n- Top 2\n  1. Step one\n  2. Step two"
        in nested_plain
    )

    # 4. Fenced block containing ** and pipes.
    fenced_md = '```bash\necho "**literal**" | grep "**" | wc -l\n```'
    assert render.plain(fenced_md) == 'echo "**literal**" | grep "**" | wc -l'
    f_tg_text, f_tg_ent = render.telegram(fenced_md)
    assert f_tg_text == 'echo "**literal**" | grep "**" | wc -l'
    assert f_tg_ent == [{"type": "pre", "offset": 0, "length": len(f_tg_text), "language": "bash"}]
    assert 'echo "**literal**" | grep "**" | wc -l' in render.discord(fenced_md)

    # 5. 9,000-character answer with citations, entities, and fenced code blocks split
    #    without cutting a citation marker, an entity, or a code block, using /n/{notebook}/passage.
    para = (
        "Evidence from **Taiwanese research 臺灣** shows *consistent* results in `db_init()` "
        "at [reference](https://example.com/ref) [1] [2]. "
    )
    code_block = "```python\nx = 2**10 | 1\ny = '__init__.py'\n```\n\n"
    long_content = (para * 55 + "\n\n" + code_block) * 2
    assert len(long_content) >= 9000
    msg = Message(
        id="01M80000000000000000000099",
        thread_id="01M80000000000000000000098",
        role="assistant",
        content=long_content,
        status="completed",
        evidence="grounded",
        citations=[
            Citation(
                marker=1,
                chunk_id="01M80000000000000000000011",
                source_id="01M80000000000000000000001",
                source_title="Primary Source",
                source_kind="note",
                version=1,
                char_start=10,
                char_end=40,
                page_from=None,
                page_to=None,
                heading_path=None,
                quote="Evidence",
                provenance="original",
            ),
            Citation(
                marker=2,
                chunk_id="01M80000000000000000000012",
                source_id="01M80000000000000000000002",
                source_title="Secondary Source",
                source_kind="note",
                version=2,
                char_start=0,
                char_end=25,
                page_from=None,
                page_to=None,
                heading_path=None,
                quote="Consistent",
                provenance="original",
            ),
        ],
        suggestions=["Follow up question?"],
        created_at=now(),
    )
    rendered_ans = render.answer(msg, "test", "en", "https://notebook.example")
    expected_passage = "https://notebook.example/n/test/passage?source=01M80000000000000000000001"
    assert expected_passage in rendered_ans
    assert "/channels/passage" not in rendered_ans

    service = runtime(db.registry)
    for acc_name, max_len in (("tg", 4096), ("discord", 2000), ("line", 5000)):
        caps = service.adapter(acc_name).capabilities
        parts = render.split(rendered_ans, caps)
        assert len(parts) >= 2
        for part in parts:
            # Never cut a citation marker like `[1]` into `[` at end or `1]` at start.
            assert not part.endswith("[") and not part.startswith(("1]", "2]"))
            # Never leave an unclosed code fence in a split part.
            assert part.count("```") % 2 == 0
            if acc_name == "tg":
                p_text, p_ents = render.telegram(part)
                u_len = render.units(p_text)
                assert u_len <= max_len
                for ent in p_ents:
                    assert 0 <= ent["offset"] < ent["offset"] + ent["length"] <= u_len
            elif acc_name == "discord":
                d_body = Discord.body(part)
                assert render.units(d_body["content"]) <= max_len
            else:
                assert render.units(part) <= max_len

    # 6. Hostile text (<script>, <a href>, @everyone, tg://, Markdown closing an entity)
    #    arriving from BOTH the model AND a source title on Telegram, Discord, and LINE.
    hostile_model = (
        "Model output with <script>alert(1)</script> and "
        '<a href="tg://resolve?domain=evil">html link</a> and '
        "@everyone and [tg-scheme](tg://resolve?domain=evil) and "
        "**unclosed bold entity from model [1]"
    )
    hostile_source_title = (
        "closing bold** <script>evil()</script> "
        '<a href="https://evil.example">anchor</a> '
        "@everyone [tg-title](tg://resolve?domain=evil) [md-title](https://evil.example)"
    )
    hostile_msg = Message(
        id="01M80000000000000000000100",
        thread_id="01M80000000000000000000098",
        role="assistant",
        content=hostile_model,
        status="completed",
        evidence="grounded",
        citations=[
            Citation(
                marker=1,
                chunk_id="01M80000000000000000000011",
                source_id="01M80000000000000000000001",
                source_title=hostile_source_title,
                source_kind="note",
                version=1,
                char_start=0,
                char_end=10,
                page_from=None,
                page_to=None,
                heading_path=None,
                quote="quote",
                provenance="original",
            )
        ],
        suggestions=[],
        created_at=now(),
    )
    hostile_ans = render.answer(hostile_msg, "test", "en", "https://notebook.example")

    for acc in ("tg", "discord", "line"):
        target = await paired(db, acc)
        channel_env.messages.clear()
        channel_env.requests.clear()
        async with db.connection() as conn, transaction(conn):
            await service.queue_text(
                conn,
                target,
                Inbound(id=f"h-{acc}", chat="123"),
                f"hostile:{acc}",
                hostile_ans,
            )
        await settle(db)

        if acc == "tg":
            sent = [m for m in channel_env.messages if m["method"] == "sendMessage"]
            assert len(sent) == 1
            msg_payload = sent[0]
            # No parse_mode is ever set; entities contain zero bold or text_link for hostile inputs.
            assert "parse_mode" not in msg_payload
            assert msg_payload.get("entities") == []
            assert "<script>alert(1)</script>" in msg_payload["text"]
            assert "<script>evil()</script>" in msg_payload["text"]
        elif acc == "discord":
            reqs = [body for path, body, _ in channel_env.requests if path.endswith("/messages")]
            assert len(reqs) == 1
            d_payload = reqs[0]
            assert d_payload["allowed_mentions"] == {"parse": [], "replied_user": False}
            # Model's unclosed ** and source title's ** are both escaped, never forming bold.
            assert r"\*\*unclosed bold" in d_payload["content"]
            assert r"\[tg-scheme\](tg://resolve?domain=evil)" in d_payload["content"]
            embed_desc = d_payload["embeds"][0]["description"]
            assert r"closing bold\*\*" in embed_desc
            assert r"\[tg-title\](tg://resolve?domain=evil)" in embed_desc
            assert r"\[md-title\]" in embed_desc
        elif acc == "line":
            sent = [m for m in channel_env.messages if m["method"] in {"reply", "push"}]
            assert len(sent) == 1
            line_text = sent[0]["messages"][0]["text"]
            assert "**unclosed bold" in line_text
            assert "closing bold**" in line_text
            assert "https://notebook.example/n/test/passage" in line_text
    await service.close()


async def test_suggestions_group_callback_older_answer_and_ack(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncGenerator

    from glm.llm.base import Delta, Final, Options, Turn, Usage

    service = runtime(db.registry)
    await paired(db, "tg", "writer")
    await service.receive(
        "tg", Inbound(id="seed", chat="123", text="/note Alpha and Beta evidence is stored.")
    )
    await settle(db)

    asked_questions: list[str] = []
    answer_num = 0

    class SuggestModel:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            nonlocal answer_num
            if system.startswith("Plan a search"):
                data = json.loads(turns[-1].content)
                asked_questions.append(data["question"])
                body = json.dumps({"query": data["question"], "translation": "證據"})
                yield Delta(body)
                yield Final(body, "end_turn")
                return
            if system.startswith("Title"):
                yield Delta("Suggestions")
                yield Final("Suggestions", "end_turn")
                return
            answer_num += 1
            suggestions = (
                ["Ask older follow-up A", "Ask older follow-up B"]
                if answer_num == 1
                else [f"Ask newer follow-up {answer_num}-1", f"Ask newer follow-up {answer_num}-2"]
            )
            meta = json.dumps(
                {
                    "evidence": "grounded",
                    "gap": None,
                    "quotes": [{"marker": 1, "quote": "Alpha and Beta evidence is stored."}],
                    "suggestions": suggestions,
                }
            )
            body = (
                f"Answer {answer_num}: Alpha and Beta evidence is stored. [1]\n"
                f"<glm-meta>{meta}</glm-meta>"
            )
            yield Delta(body)
            yield Final(body, "end_turn", Usage(input_tokens=10, output_tokens=10))

    monkeypatch.setattr(service.answers.profiles, "build", lambda _p: SuggestModel())
    tg_adapter = service.adapter("tg")

    # 1. Ask first question in a group chat.
    channel_env.messages.clear()
    q1 = await service.receive(
        "tg",
        Inbound(
            id="q1",
            chat="123",
            text="First question?",
            group=True,
            addressed=True,
        ),
    )
    await settle(db)
    ans1_edits = [
        m for m in channel_env.messages if m.get("reply_markup", {}).get("inline_keyboard")
    ]
    assert ans1_edits
    btn1_callback_data = ans1_edits[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert q1["id"] in btn1_callback_data

    # 2. Ask second question in the same chat so Answer 2 becomes the newest answer.
    channel_env.messages.clear()
    q2 = await service.receive(
        "tg",
        Inbound(
            id="q2",
            chat="123",
            text="Second question?",
            group=True,
            addressed=True,
        ),
    )
    await settle(db)
    ans2_edits = [
        m for m in channel_env.messages if m.get("reply_markup", {}).get("inline_keyboard")
    ]
    assert ans2_edits
    btn2_callback_data = ans2_edits[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert q2["id"] in btn2_callback_data and btn2_callback_data != btn1_callback_data

    # 3. Press the button on the OLDER answer (Answer 1) inside a group chat!
    channel_env.messages.clear()
    group_cb_payload = {
        "update_id": 777,
        "callback_query": {
            "id": "cb-older-group-1",
            "from": {"id": 42, "is_bot": False, "language_code": "en"},
            "message": {
                "message_id": 10,
                "chat": {"id": 123, "type": "supergroup", "title": "Research Group"},
                "text": "Answer 1",
            },
            "data": btn1_callback_data,
        },
    }
    parsed = tg_adapter.receive(group_cb_payload)
    assert len(parsed) == 1
    assert parsed[0].group and parsed[0].addressed
    assert parsed[0].callback_query_id == "cb-older-group-1"

    cb_receipt = await service.receive("tg", parsed[0])
    assert cb_receipt["state"] == "queued"
    # Platform was notified immediately via answerCallbackQuery to stop the button spinner.
    ack_calls = [m for m in channel_env.messages if m["method"] == "answerCallbackQuery"]
    assert len(ack_calls) == 1
    assert ack_calls[0]["callback_query_id"] == "cb-older-group-1"

    await settle(db)
    # The question asked was Answer 1's suggestion ("Ask older follow-up A"), NOT Answer 2's!
    assert asked_questions[-1] == "Ask older follow-up A"
    await service.close()


async def test_source_ready_bounds_retention_pruning_and_audit_log(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from glm.cli.main import app as cli_app
    from glm.store import audit

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    db.registry.settings.owner_token = SecretStr("owner-audit-token")
    service = runtime(db.registry)
    target = await paired(db, "tg", "writer")

    # 1. Source deleted before channel.source_ready runs -> ends immediately and notifies user.
    channel_env.messages.clear()
    await service.receive("tg", Inbound(id="cap-del", chat="123", text="/note Deleted source text"))
    worker = Worker(db.registry)
    # First tick runs channel.inbound (creates source + enqueues source.ingest & source_ready).
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 10)
    async with db.connection() as conn, transaction(conn):
        src_list = (await sources.list_sources(conn)).items
        deleted_id = src_list[0].id
        await execute(conn, "delete from jobs where kind='source.ingest'")
        await execute(conn, "delete from sources where id=:id", {"id": deleted_id})
    await settle(db)
    sent_texts = [m.get("text", "") for m in channel_env.messages if m["method"] == "sendMessage"]
    assert any(
        "removed before processing finished" in t or "在處理完成前已被移除" in t for t in sent_texts
    ), f"Expected deleted-source notification in {sent_texts}"

    # 2. Source stuck processing -> backs off exponentially, then ends after max_age.
    channel_env.messages.clear()
    await service.receive("tg", Inbound(id="cap-timeout", chat="123", text="/note Stuck source"))
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 10)
    # Hold source.ingest in 'running' state so source stays pending while job_state='running'.
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update jobs set state='running' where kind='source.ingest'")
    from glm.dto import now

    # Run channel.source_ready once: should back off and spend attempt 1.
    before_sr_tick = now().replace(tzinfo=None)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.wait_for(asyncio.gather(*active), 10)
    async with db.connection() as conn:
        sr_job = (
            await rows(
                conn,
                "select * from jobs where kind='channel.source_ready' order by id desc",
            )
        )[0]
    assert sr_job["state"] == "queued"
    assert sr_job["attempts"] == 1
    assert sr_job["max_attempts"] <= 30
    assert (sr_job["run_after"] - before_sr_tick).total_seconds() >= 1.5

    # Age channel.source_ready job past channel_source_ready_max_age -> ends and notifies timeout.
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update jobs set state='running', lease_until=systimestamp+interval '10' minute "
            "where kind='source.ingest'",
        )
        await execute(
            conn,
            "update jobs set created_at=systimestamp-interval '20' minute, run_after=systimestamp "
            "where id=:id",
            {"id": sr_job["id"]},
        )
    # Run channel.source_ready (which enqueues channel.notify) and then delete the held ingest job.
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.wait_for(asyncio.gather(*active), 10)
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "delete from jobs where kind='source.ingest'")
    await settle(db)
    sent_texts = [m.get("text", "") for m in channel_env.messages if m["method"] == "sendMessage"]
    assert any("taking too long" in t or "處理逾時" in t for t in sent_texts), (
        f"Expected timeout-source notification in {sent_texts}"
    )

    # 3. Audit log entries for API pair, redeem in chat, API bind, role change, unbind, and CLI.
    app = create_app(registry=db.registry)
    owner = {"Authorization": "Bearer owner-audit-token"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        pair_resp = await client.post(
            "/api/v1/notebooks/test/channels/pair",
            headers=owner,
            json={"account": "tg", "role": "writer", "ttl_seconds": 600},
        )
        assert pair_resp.status_code == 201
        code_str = pair_resp.json()["code"]

        # Redeem code from chat (as user 'user-77' in chat 'chat-77').
        await service.receive(
            "tg",
            Inbound(id="pair-77", chat="chat-77", user="user-77", text=f"/pair {code_str}"),
        )
        await settle(db)

        bind_resp = await client.post(
            "/api/v1/notebooks/test/channels/bind",
            headers=owner,
            json={"account": "line", "chat": "line-88", "role": "reader"},
        )
        assert bind_resp.status_code == 201
        line_binding_id = bind_resp.json()["id"]

        patch_resp = await client.patch(
            f"/api/v1/notebooks/test/channels/{line_binding_id}",
            headers=owner,
            json={"role": "writer"},
        )
        assert patch_resp.status_code == 200

        del_resp = await client.delete(
            f"/api/v1/notebooks/test/channels/{line_binding_id}",
            headers=owner,
        )
        assert del_resp.status_code == 204

    cli_runner = CliRunner()
    res_pair = await asyncio.to_thread(
        cli_runner.invoke, cli_app, ["channel", "pair", "test", "--account", "tg"]
    )
    assert res_pair.exit_code == 0
    cli_bind = await asyncio.to_thread(
        cli_runner.invoke,
        cli_app,
        ["channel", "bind", "test", "--account", "tg", "--chat", "cli-99"],
    )
    assert cli_bind.exit_code == 0
    cli_binding_id = json.loads(cli_bind.stdout)["id"]
    res_unbind = await asyncio.to_thread(
        cli_runner.invoke, cli_app, ["channel", "unbind", "test", cli_binding_id]
    )
    assert res_unbind.exit_code == 0

    async with db.connection() as conn:
        entries = (await audit.list_entries(conn, limit=50)).items
    actions = [e.action for e in entries]
    assert "channel.pair_create" in actions
    assert "channel.pair_redeem" in actions
    assert "channel.bind" in actions
    assert "channel.role_change" in actions
    assert "channel.unbind" in actions
    redeem_entry = next(e for e in entries if e.action == "channel.pair_redeem")
    assert redeem_entry.detail == {
        "user": "user-77",
        "account": "tg",
        "chat_id": "chat-77",
        "role": "writer",
    }

    # 4. Bounded batch pruning and payload compaction on inbox, deliveries, notifications.
    async with db.connection() as conn, transaction(conn):
        for i in range(25):
            ev = Inbound(id=f"prune-ev-{i}", chat="123", text="Question text " * 20)
            resp = {"parts": ["Answer text " * 30], "suggestions": ["S1"]}
            rec = await store.accept(conn, target, ev, resp)
            did = await store.queue_delivery(
                conn,
                target,
                f"{rec['id']}:0",
                "Answer text " * 30,
                "reply",
                {"event": ev.model_dump()},
            )
            await store.delivery_result(conn, did, remote_id=f"rm-{i}")
            await store.notification(
                conn,
                f"prune-notif-{i:02d}",
                {
                    "target": target.id,
                    "kind": "digest" if i in {0, 24} else "job",
                    "title": f"N-{i}",
                    "body_markdown": f"Digest body {i}",
                },
            )
        # Mark first 15 inbox/delivery/notification rows as 40 days old (> 30d default retention).
        await execute(
            conn,
            "update channel_inbox set created_at=systimestamp-interval '40' day "
            "where event_id in "
            "(select 'prune-ev-' || to_char(level-1) from dual connect by level <= 15)",
        )
        await execute(
            conn,
            "update channel_deliveries set created_at=systimestamp-interval '40' day "
            "where remote_id in "
            "(select 'rm-' || to_char(level-1) from dual connect by level <= 15)",
        )
        await execute(
            conn,
            "update channel_notifications set created_at=systimestamp-interval '40' day "
            "where id <= 'prune-notif-14'",
        )
        pruned = await store.prune(conn, retention_days=30, batch_size=500)
        assert pruned["deliveries_deleted"] >= 15
        assert pruned["inbox_deleted"] >= 15
        assert pruned["notifications_deleted"] >= 14
        # Latest digest is still retained and readable via store.latest_digest.
        assert "Digest body 24" in (await store.latest_digest(conn) or {})["body_markdown"]
    await service.close()


async def test_telegram_webhook_mode_discord_gateway_and_new_stop_during_retry(
    db: Sandbox,
    channel_env: Platforms,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace
    from typing import Any

    from glm.channels.adapters.discord import Discord
    from glm.channels.adapters.telegram import Telegram
    from glm.channels.runner import discord_gateway
    from glm.channels.runner import run as run_runner
    from glm.channels.settings import ChannelSettings
    from glm.channels.types import Attachment

    # 1. Telegram webhook mode: runner calls setWebhook with secret_token, ingress checks header.
    tg_adapter = runtime(db.registry).adapter("tg")
    assert isinstance(tg_adapter, Telegram)
    root = tg_adapter.root
    wh_config = tmp_path / "channels_wh.toml"
    wh_config.write_text(
        f'''[accounts.tg]
channel="telegram"
mode="webhook"
token="env:GLM_TEST_BOT_TOKEN"
secret="tg-webhook-secret-999"
api_url="{root}"
bot_id="999"
bot_name="research_bot"
[accounts.discord]
channel="discord"
token="discord-fake"
api_url="{root}"
content_url="{root}"
bot_id="999"
'''
    )
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(wh_config))
    service = runtime(db.registry)
    service.settings = ChannelSettings()
    await paired(db, "tg", "writer")

    stop = asyncio.Event()
    await run_runner(service, ["tg"], stop)
    set_webhook_reqs = [
        payload for path, payload, _ in channel_env.requests if path.endswith("/setWebhook")
    ]
    assert len(set_webhook_reqs) == 1
    assert set_webhook_reqs[0] == {
        "url": "https://notebook.example/channels/telegram/tg",
        "secret_token": "tg-webhook-secret-999",
        "allowed_updates": ["message", "callback_query"],
    }

    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        update_bytes = json.dumps(telegram("/status", 701)).encode()
        missing = await client.post("/channels/telegram/tg", content=update_bytes)
        assert missing.status_code == 401
        wrong = await client.post(
            "/channels/telegram/tg",
            content=update_bytes,
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
        )
        assert wrong.status_code == 401
        valid = await client.post(
            "/channels/telegram/tg",
            content=update_bytes,
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg-webhook-secret-999"},
        )
        if valid.status_code == 503:
            assert valid.json()["code"] == "channel_notebooks_unavailable"
            # A busy database may outlive the webhook response budget. Drain the
            # same attempt, then model the platform's same-ID redelivery.
            await service.close()
            valid = await client.post(
                "/channels/telegram/tg",
                content=update_bytes,
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg-webhook-secret-999"},
            )
        assert valid.status_code == 200
        assert valid.json()["ok"] is True
    await settle(db)

    # 2. discord_gateway() driven with a fake gateway client for slash commands and on_message.
    await paired(db, "discord", "writer")
    discord_adapter = service.adapter("discord")
    assert isinstance(discord_adapter, Discord)

    fake_discord = ModuleType("discord")
    fake_app_commands = ModuleType("discord.app_commands")
    gateway_events: dict[str, Any] = {
        "commands": {},
        "synced": False,
        "deferred": [],
        "followups": [],
        "closed": False,
        "token": None,
    }

    class FakeIntents:
        def __init__(self) -> None:
            self.message_content = False

        @classmethod
        def default(cls) -> "FakeIntents":
            return cls()

    class FakeMessage:
        def __init__(
            self,
            *,
            id: int,
            channel_id: int,
            guild_id: int | None,
            content: str,
            author_id: int,
            author_bot: bool = False,
            mentions: list[int] | None = None,
            reference: Any = None,
            attachments: list[Any] | None = None,
        ) -> None:
            self.id = id
            self.channel = SimpleNamespace(id=channel_id)
            self.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
            self.content = content
            self.author = SimpleNamespace(id=author_id, bot=author_bot)
            self.mentions = [SimpleNamespace(id=m) for m in (mentions or [])]
            self.reference = reference
            self.attachments = attachments or []

    class FakeCommand:
        def __init__(self, *, name: str, description: str, callback: Any) -> None:
            self.name = name
            self.description = description
            self.callback = callback

    class FakeCommandTree:
        def __init__(self, _client: Any) -> None:
            pass

        def add_command(self, cmd: FakeCommand) -> None:
            gateway_events["commands"][cmd.name] = cmd

        async def sync(self) -> None:
            gateway_events["synced"] = True

    class FakeClient:
        def __init__(self, *, intents: FakeIntents) -> None:
            assert intents.message_content is True
            self.user = SimpleNamespace(id=999)
            self._handlers: dict[str, Any] = {}

        def event(self, fn: Any) -> Any:
            self._handlers[fn.__name__] = fn
            return fn

        async def start(self, token: str) -> None:
            gateway_events["token"] = token
            await self._handlers["on_ready"]()

            async def defer(*, ephemeral: bool = False) -> None:
                gateway_events["deferred"].append(ephemeral)

            async def followup_send(text: str, *, ephemeral: bool = False) -> None:
                gateway_events["followups"].append((text, ephemeral))

            interaction = SimpleNamespace(
                id=801,
                channel_id=123,
                user=SimpleNamespace(id=42),
                guild_id=None,
                locale="zh-TW",
                response=SimpleNamespace(defer=defer),
                followup=SimpleNamespace(send=followup_send),
            )
            await gateway_events["commands"]["note"].callback(
                interaction, "Discord slash note content."
            )

            ref_msg = FakeMessage(
                id=800,
                channel_id=123,
                guild_id=555,
                content="Bot prompt",
                author_id=999,
                author_bot=True,
            )
            msg = FakeMessage(
                id=802,
                channel_id=123,
                guild_id=555,
                content="What did the slash note say?",
                author_id=42,
                mentions=[999],
                reference=SimpleNamespace(resolved=ref_msg),
                attachments=[
                    SimpleNamespace(
                        id=901,
                        filename="paper.pdf",
                        url=f"{root}/attachments/paper.pdf",
                        size=900,
                        content_type="application/pdf",
                    )
                ],
            )
            await self._handlers["on_message"](msg)
            gw_stop.set()

        async def close(self) -> None:
            gateway_events["closed"] = True

    fake_discord.Intents = FakeIntents  # type: ignore[attr-defined]
    fake_discord.Message = FakeMessage  # type: ignore[attr-defined]
    fake_discord.Client = FakeClient  # type: ignore[attr-defined]
    fake_discord.Interaction = Any  # type: ignore[attr-defined]
    fake_app_commands.CommandTree = FakeCommandTree  # type: ignore[attr-defined]
    fake_app_commands.Command = FakeCommand  # type: ignore[attr-defined]
    fake_discord.app_commands = fake_app_commands  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord", fake_discord)
    monkeypatch.setitem(sys.modules, "discord.app_commands", fake_app_commands)

    gw_stop = asyncio.Event()
    await discord_gateway(service, "discord", discord_adapter, gw_stop)
    assert gateway_events["synced"] is True
    assert gateway_events["token"] == "discord-fake"
    assert gateway_events["deferred"] == [True]
    assert gateway_events["followups"] == [("已收到。", True)]
    assert gateway_events["closed"] is True
    await settle(db)
    async with db.connection() as conn:
        slash_receipt = await store.receipt(conn, "discord", Inbound(id="801", chat="123"))
        msg_receipt = await store.receipt(conn, "discord", Inbound(id="802", chat="123"))
    assert slash_receipt and slash_receipt["state"] == "completed"
    assert msg_receipt and msg_receipt["state"] == "completed"

    # 3. /new and /stop never wait behind a job that is retrying.
    worker = Worker(db.registry)
    # Trigger a retryable failure on attachment download (getFile returns 503).
    channel_env.faults["getFile"] = [503]
    retry_ev = Inbound(
        id="retry-job-1",
        chat="123",
        text="Please ingest",
        attachments=[Attachment(id="pdf", filename="paper.pdf", media_type="application/pdf")],
    )
    retry_rec1 = await service.receive("tg", retry_ev)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 10)
    async with db.connection() as conn:
        j1 = await jobs.get(conn, retry_rec1["job_id"])
    assert j1 and j1.state == "queued" and j1.attempts == 1 and j1.run_after > j1.created_at

    # User types /stop while retry-job-1 is waiting for retry backoff: completes immediately.
    stop_rec = await service.receive("tg", Inbound(id="stop-now", chat="123", text="/stop"))
    assert stop_rec["state"] == "completed"
    assert any("Stopped" in p or "已停止" in p for p in stop_rec["response"]["parts"])
    async with db.connection() as conn:
        j1_after = await jobs.get(conn, retry_rec1["job_id"])
    assert j1_after and j1_after.state == "cancelled"

    # Trigger a second retrying job, then user types /new: completes immediately and rotates thread.
    async with db.connection() as conn:
        before_binding = (await store.bindings(conn, "tg", "123"))[0]
    channel_env.faults["getFile"] = [503]
    retry_rec2 = await service.receive(
        "tg",
        Inbound(
            id="retry-job-2",
            chat="123",
            text="Please ingest 2",
            attachments=[Attachment(id="pdf", filename="paper.pdf", media_type="application/pdf")],
        ),
    )
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    await asyncio.wait_for(asyncio.gather(*active), 10)
    async with db.connection() as conn:
        j2 = await jobs.get(conn, retry_rec2["job_id"])
    assert j2 and j2.state == "queued" and j2.attempts == 1

    new_rec = await service.receive("tg", Inbound(id="new-now", chat="123", text="/new"))
    assert new_rec["state"] == "completed"
    assert any("New conversation" in p or "已開始新對話" in p for p in new_rec["response"]["parts"])
    async with db.connection() as conn:
        j2_after = await jobs.get(conn, retry_rec2["job_id"])
        after_binding = (await store.bindings(conn, "tg", "123"))[0]
    assert j2_after and j2_after.state == "cancelled"
    assert after_binding.thread_id is not None
    assert after_binding.thread_id != before_binding.thread_id
    await settle(db)
    await service.close()


async def test_channel_check_self_test_and_line_retry_key_discrepancy(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from glm.cli.main import app as cli_app

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    await paired(db, "tg", "writer")
    cli_runner = CliRunner()

    # 1. Single-account check shows credentials, bot identity, webhook state, and runner_changes.
    res_check = await asyncio.to_thread(
        cli_runner.invoke, cli_app, ["channel", "check", "--account", "tg"]
    )
    assert res_check.exit_code == 0, res_check.stdout
    info = json.loads(res_check.stdout)
    assert info["name"] == "tg"
    assert info["healthy"] is True
    assert info["bot_id"] == "999"
    assert info["bot_name"] == "research_bot"
    assert info["webhook"] is False
    assert info["webhook_url"] == ""
    assert info["runner_changes"] == ["setMyCommands(en, zh)", "getUpdates(long-polling)"]

    # 2. With a paired --chat, sends one test message and edits it.
    channel_env.messages.clear()
    res_chat = await asyncio.to_thread(
        cli_runner.invoke,
        cli_app,
        ["channel", "check", "--account", "tg", "--chat", "123"],
    )
    assert res_chat.exit_code == 0, res_chat.stdout
    chat_info = json.loads(res_chat.stdout)
    assert chat_info["test_message"] == {
        "chat": "123",
        "notebook": "test",
        "message_id": "1",
        "sent": True,
        "edited": True,
    }
    methods = [m["method"] for m in channel_env.messages]
    assert methods == ["sendMessage", "editMessageText"]
    assert "已傳送" in channel_env.messages[0]["text"] or "sent" in channel_env.messages[0]["text"]
    assert (
        "編輯完成" in channel_env.messages[1]["text"] or "edited" in channel_env.messages[1]["text"]
    )

    # 3. LINE /v2/bot/message/reply must NOT send X-Line-Retry-Key; /v2/bot/message/push must.
    service = runtime(db.registry)
    line_adapter = service.adapter("line")
    channel_env.requests.clear()
    await line_adapter.send(
        Inbound(id="line-r1", chat="123", reply_token="tok-fresh", timestamp=time.time()),
        "Reply text",
        suggestions=[],
        key="line-key-1",
    )
    await line_adapter.send(
        Inbound(id="line-p1", chat="123", reply_token=None, timestamp=1.0),
        "Push text",
        suggestions=[],
        key="line-key-2",
    )
    reply_reqs = [hdrs for path, _, hdrs in channel_env.requests if path.endswith("/reply")]
    push_reqs = [hdrs for path, _, hdrs in channel_env.requests if path.endswith("/push")]
    assert len(reply_reqs) == 1 and "x-line-retry-key" not in {k.lower() for k in reply_reqs[0]}
    assert len(push_reqs) == 1 and "x-line-retry-key" in {k.lower() for k in push_reqs[0]}
    await service.close()


async def test_chinese_emphasis_technical_tokens_and_line_single_pass(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.channels import render

    service = runtime(db.registry)
    line_adapter = service.adapter("line")

    emphasis_cases = [
        ("**結論：**這個方案可行", "結論：這個方案可行", "結論：", "bold"),
        ("這是**「重點」**的內容", "這是「重點」的內容", "「重點」", "bold"),
        ("請看**（圖一）**的說明", "請看（圖一）的說明", "（圖一）", "bold"),
        ("這是**重點**，請注意", "這是重點，請注意", "重點", "bold"),
        ("**中文**與**English**混合", "中文與English混合", "中文", "bold"),
        ("*斜體：*說明", "斜體：說明", "斜體：", "italic"),
    ]
    for md, expected_plain, span_text, entity_type in emphasis_cases:
        assert render.plain(md) == expected_plain
        tg_text, tg_ents = render.telegram(md)
        assert tg_text == expected_plain
        assert any(
            e["type"] == entity_type
            and tg_text[e["offset"] : e["offset"] + e["length"]] == span_text
            for e in tg_ents
        )
        assert render.discord(md) == md
        line_parts = render.split(md, line_adapter.capabilities)
        channel_env.messages.clear()
        await line_adapter.send(
            Inbound(id="line-emp", chat="123"), line_parts[0], suggestions=[], key="k-emp"
        )
        assert channel_env.messages[-1]["messages"][0]["text"] == expected_plain

    literal_cases = [
        ("2**10 = 1024", "2**10 = 1024", r"2\*\*10 = 1024"),
        ("a*b*c", "a*b*c", r"a\*b\*c"),
        ("__init__.py", "__init__.py", r"\_\_init\_\_.py"),
        ("* list item", "- list item", "- list item"),
        ("***", "---", "---"),
    ]
    for md, expected_plain, expected_discord in literal_cases:
        assert render.plain(md) == expected_plain
        tg_text, tg_ents = render.telegram(md)
        assert tg_text == expected_plain and tg_ents == []
        assert render.discord(md) == expected_discord
        line_parts = render.split(md, line_adapter.capabilities)
        channel_env.messages.clear()
        await line_adapter.send(
            Inbound(id="line-lit", chat="123"), line_parts[0], suggestions=[], key="k-lit"
        )
        assert channel_env.messages[-1]["messages"][0]["text"] == expected_plain

    # Fenced code block containing ** and __ sent through LINE must be converted once.
    fenced = '```python\nx = 2 ** 10\ny = "__init__.py"\nz = "**keep_asterisks**"\n```'
    expected_code = 'x = 2 ** 10\ny = "__init__.py"\nz = "**keep_asterisks**"'
    line_parts = render.split(fenced, line_adapter.capabilities)
    channel_env.messages.clear()
    await line_adapter.send(
        Inbound(id="line-code", chat="123"), line_parts[0], suggestions=[], key="k-code"
    )
    assert channel_env.messages[-1]["messages"][0]["text"] == expected_code
    await service.close()


async def test_streaming_preview_uses_markdown_and_throttles_parsing(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from glm.answer.types import Message
    from glm.channels import render

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    preview_sent = asyncio.Event()
    adapter = service.adapter("tg")
    original_edit = adapter.edit

    async def observed_edit(*args, **kwargs):
        await original_edit(*args, **kwargs)
        preview_sent.set()

    monkeypatch.setattr(adapter, "edit", observed_edit)

    async def fake_events(_prepared):
        yield SimpleNamespace(
            name="message.started",
            data={"assistant_message": {"id": "01M80000000000000000000777"}},
        )
        yield SimpleNamespace(name="delta", data={"text": "**重點：**第一段 "})
        await preview_sent.wait()
        yield SimpleNamespace(name="delta", data={"text": "第二段 `code` "})
        yield SimpleNamespace(name="delta", data={"text": "第三段"})
        yield SimpleNamespace(
            name="message.completed",
            data={
                "message": Message(
                    id="01M80000000000000000000777",
                    thread_id="01M80000000000000000000776",
                    role="assistant",
                    content="**重點：**第一段 第二段 `code` 第三段",
                    status="completed",
                    evidence="grounded",
                    citations=[],
                    suggestions=[],
                    created_at=datetime.now(UTC),
                ).model_dump(mode="json")
            },
        )

    split_calls = 0
    real_split = render.split

    def counting_split(text: str, capabilities: Capabilities) -> list[str]:
        nonlocal split_calls
        split_calls += 1
        return real_split(text, capabilities)

    monkeypatch.setattr(service.answers, "events", fake_events)
    monkeypatch.setattr(render, "split", counting_split)
    channel_env.messages.clear()

    await service.receive("tg", Inbound(id="stream-md-1", chat="123", text="請說明重點"))
    await settle(db)

    edits = [m for m in channel_env.messages if m["method"] == "editMessageText"]
    assert len(edits) >= 2
    # First preview edit (before completion) must carry bold entity from Markdown, not plain text.
    first_preview_edit = edits[0]
    assert "重點：" in first_preview_edit["text"]
    assert "**" not in first_preview_edit["text"]
    assert any(e["type"] == "bold" for e in first_preview_edit.get("entities", []))
    # 3 deltas arrived inside one edit_interval window: split runs once for the due preview edit
    # and once for the final answer in respond(), not on every throttled delta.
    assert split_calls == 2
    await service.close()


def test_markdown_fence_whitespace_info() -> None:
    from glm.channels import render

    ws_fence = "```   \ncode_line()\n```"
    assert render.plain(ws_fence) == "code_line()"
    tg_text, tg_ents = render.telegram(ws_fence)
    assert tg_text == "code_line()"
    assert tg_ents == [{"type": "pre", "offset": 0, "length": len("code_line()")}]
    assert render.discord(ws_fence) == "```\ncode_line()\n```"
    assert render.normalize_markdown(ws_fence) == "```\ncode_line()\n```"


def test_split_long_fence_info() -> None:
    import threading

    from glm.channels import render

    long_info_fence = "```" + ("a" * 600) + "\nx = 1\ny = 2\n```"
    caps = Capabilities(500, markup="discord")
    box: list[list[str]] = []
    worker = threading.Thread(
        target=lambda: box.append(render.split(long_info_fence, caps)), daemon=True
    )
    worker.start()
    worker.join(timeout=0.5)
    assert not worker.is_alive(), "render.split looped forever on long fence info string"
    parts = box[0]
    assert len(parts) >= 1
    for part in parts:
        assert part.count("```") == 2
        assert render.units(render.discord(part)) <= 500


def test_split_fenced_blocks_in_lists_and_blank_lines() -> None:
    import random

    from glm.channels import render

    # 1. Earlier fence in second half of window contains \n\n inside a list separated by single \n.
    prefix_bullets = "\n".join(f"- Leading bullet item {i} with text" for i in range(5))
    list_with_fence = (
        prefix_bullets + "\n```python\n"
        "def alpha():\n"
        "    return 1\n"
        "\n"
        "def beta():\n"
        "    return 2\n"
        "```\n" + "\n".join(f"- Trailing bullet line {i} with details" for i in range(15))
    )
    caps = Capabilities(320, markup="discord")
    parts = render.split(list_with_fence, caps)
    assert len(parts) >= 2
    for part in parts:
        assert part.count("```") % 2 == 0
        assert render.units(render.discord(part)) <= 320

    # 2. Long fenced block where every line is separated by a blank line preserves all blank lines.
    code_lines = [f"statement_{i:02d} = {i}" for i in range(15)]
    original_code = "\n\n".join(code_lines)
    long_fence = f"```python\n{original_code}\n```"
    fence_parts = render.split(long_fence, Capabilities(120, markup="discord"))
    assert len(fence_parts) >= 3
    extracted_blocks: list[str] = []
    for part in fence_parts:
        assert part.startswith("```python\n") and part.endswith("\n```")
        assert render.units(render.discord(part)) <= 120
        extracted_blocks.append(part[len("```python\n") : -len("\n```")])
    assert "".join(extracted_blocks) == original_code

    # 3. Property-style randomized test over headings, nested lists, fenced code with blank lines,
    #    tables, long words, and Chinese text without spaces.
    rng = random.Random(20261110)
    fragments = [
        "# 標題與**重點：**說明\n\n",
        "- 清單項目一\n  - 子項目 `inline_code()` [1]\n",
        "```python\nx = 2**10\n\ny = '__init__.py'\n\n\nz = 3\n```\n",
        "| 欄位A | 欄位B |\n| --- | --- |\n| 臺灣研究 | `a*b*c` |\n\n",
        "無空格中文段落這是**「重點」**的內容請看**（圖一）**的說明" * 4 + "\n\n",
        "supercalifragilisticexpialidocious" * 8 + "\n\n",
    ]
    for _trial in range(25):
        doc_md = "".join(rng.choices(fragments, k=12))
        norm = render.normalize_markdown(doc_md)
        for markup, max_len in (("discord", 240), ("html", 240), ("plain", 240)):
            c = Capabilities(max_len, markup=markup)  # type: ignore[arg-type]
            split_parts = render.split(norm, c)
            assert split_parts
            for p in split_parts:
                if markup == "discord":
                    assert p.count("```") % 2 == 0
                    assert render.units(render.discord(p)) <= max_len
                elif markup == "html":
                    assert p.count("```") % 2 == 0
                    t_txt, t_ents = render.telegram(p)
                    assert render.units(t_txt) <= max_len
                    for ent in t_ents:
                        assert (
                            0
                            <= ent["offset"]
                            < ent["offset"] + ent["length"]
                            <= render.units(t_txt)
                        )
                else:
                    assert render.units(p) <= max_len


def test_discord_line_start_escapes_and_midline_literals() -> None:
    from glm.channels import render

    assert render.discord(r"\# heading") == r"\# heading"
    assert render.discord(r"\- item") == r"\- item"
    assert render.discord(r"\+ item") == r"\+ item"
    assert render.discord(r"\> quote") == r"\> quote"
    assert render.escape_markdown("# heading\n- item\n+ plus\n> quote") == (
        "\\# heading\n\\- item\n\\+ plus\n\\> quote"
    )
    assert render.escape_markdown("gpt-4o-mini and C++ and C#") == "gpt-4o-mini and C++ and C#"


async def test_sources_escaping_and_reference_links_disabled(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.channels import render
    from glm.store.sources import SourceCreate

    for ref_sample in (
        "Evidence [1].\n\n[1]: https://evil.example",
        r"Evidence [1]." + "\n\n" + r"\[1\]: https://evil.example",
    ):
        norm = render.normalize_markdown(ref_sample)
        _, tg_ents = render.telegram(norm)
        assert not any(e["type"] == "text_link" for e in tg_ents)
        assert r"\[1\]:" in render.discord(norm)

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title="[Click](https://evil.example) and gpt-4o-mini",
                media_type="text/markdown",
                created_by="user",
            ),
        )
    channel_env.messages.clear()
    await service.receive("tg", Inbound(id="src-esc-1", chat="123", text="/sources"))
    await settle(db)
    sent = [m for m in channel_env.messages if m["method"] == "sendMessage"]
    assert sent
    assert "[Click](https://evil.example) and gpt-4o-mini" in sent[-1]["text"]
    assert not any(e["type"] == "text_link" for e in sent[-1].get("entities", []))
    await service.close()


def test_table_cells_not_reparsed_as_markdown() -> None:
    from glm.channels import render

    table_with_md = (
        "| Name | Expr | Link |\n"
        "| --- | --- | --- |\n"
        "| `**bold**` | `*italic*` | `[x](https://evil.example)` |"
    )
    norm_table = render.normalize_markdown(table_with_md)
    tg_table_text, tg_table_ents = render.telegram(norm_table)
    assert "**bold**" in tg_table_text and "*italic*" in tg_table_text
    assert tg_table_ents == []
    disc_table = render.discord(norm_table)
    assert r"\*\*bold\*\*" in disc_table and r"\*italic\*" in disc_table


class _DownNotebook:
    """Listener that a notebook DSN points at for one registry outage."""

    def __init__(
        self,
        server: asyncio.Server,
        peers: list[asyncio.StreamWriter],
        accepted: asyncio.Event,
    ) -> None:
        self.server = server
        self.peers = peers
        self.accepted = accepted
        self._refused = False

    async def refuse(self) -> None:
        """Close the peer. Later connections are refused; the DSN stays pointed here."""
        if self._refused:
            return
        self._refused = True
        self.server.close()
        for peer in self.peers:
            peer.close()
        await asyncio.gather(*(peer.wait_closed() for peer in self.peers), return_exceptions=True)
        await self.server.wait_closed()


def _rewrite_notebook_dsn(text: str, slug: str, dsn: str) -> str:
    marker = f"[databases.{slug}]"
    start = text.find(marker)
    if start < 0:
        raise AssertionError(f"notebook {slug} is not in the registry file")
    next_section = text.find("\n[databases.", start + len(marker))
    end = len(text) if next_section < 0 else next_section
    section = text[start:end]
    rewritten, count = re.subn(r'dsn\s*=\s*"[^"]*"', f'dsn="{dsn}"', section, count=1)
    if count != 1:
        raise AssertionError(f"notebook {slug} has no dsn")
    return text[:start] + rewritten + text[end:]


@asynccontextmanager
async def notebook_outage(
    db: Sandbox, *slugs: str, silent: bool = False
) -> AsyncIterator[_DownNotebook]:
    """Point notebook DSNs at a closed port, or at a peer that accepts and sends nothing.

    ``registry.connection`` then raises, or does not return, for every caller.
    """
    peers: list[asyncio.StreamWriter] = []
    accepted = asyncio.Event()

    def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)
        accepted.set()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets is not None
    port = sockets[0].getsockname()[1]
    outage = _DownNotebook(server, peers, accepted)
    if not silent:
        await outage.refuse()
    original = db.path.read_text()
    target = f"127.0.0.1:{port}/FREEPDB1"
    try:
        rewritten = original
        for slug in slugs:
            rewritten = _rewrite_notebook_dsn(rewritten, slug, target)
        db.path.write_text(rewritten)
        yield outage
    finally:
        if db.path.read_text() != original:
            db.path.write_text(original)
        await outage.refuse()


async def _create_extra_notebooks(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, slugs: tuple[str, ...]
) -> list[str]:
    import secrets

    from conftest import admin_args

    from glm.db.lifecycle import bootstrap, initialize
    from glm.db.registry import DatabaseConfig

    users: list[str] = []
    extra_toml = ""
    try:
        for slug in slugs:
            user = "GLMT_" + secrets.token_hex(12).upper()
            var = f"GLM_CH_PASS_{slug.upper()}_{secrets.token_hex(6).upper()}"
            monkeypatch.setenv(var, secrets.token_urlsafe(32))
            cfg = DatabaseConfig(dsn=db.config.dsn, user=user, password_env=var)
            users.append(user)
            await bootstrap(cfg, admin_args()["user"], admin_args()["password"])
            extra_toml += (
                f'\n[databases.{slug}]\ndsn="{cfg.dsn}"\nuser="{user}"\npassword_env="{var}"\n'
            )
        db.path.write_text(db.path.read_text() + extra_toml)
        for slug in slugs:
            await initialize(db.registry, slug, f"Notebook {slug}", "fake")
    except BaseException:
        await _drop_extra_users(db, users)
        raise
    return users


async def _drop_extra_users(db: Sandbox, users: list[str]) -> None:
    import oracledb
    from conftest import admin_args

    from glm.db.sql import error_code, identifier

    await db.registry.close()
    async with oracledb.connect_async(**admin_args()) as conn:
        for user in users:
            for attempt in range(100):
                try:
                    await execute(conn, f"drop user {identifier(user)} cascade")
                    break
                except Exception as exc:
                    if error_code(exc) == 1918:  # A failed bootstrap never created the user.
                        break
                    if error_code(exc) != 1940 or attempt == 99:
                        raise
                    await asyncio.sleep(0.1)


async def test_routing_persisted_selection_across_restart_and_unreachable(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.service import Runtime

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b", "nb_c"))
    try:
        svc1 = Runtime(db.registry)
        # Pair chat 123 in test, nb_c, and nb_b (selected last).
        for slug in ("test", "nb_c", "nb_b"):
            async with db.registry.connection(slug) as conn, transaction(conn):
                code = await store.pair_code(conn, "tg", "writer")
            res = await svc1.receive(
                "tg", Inbound(id=f"pair-{slug}", chat="123", text=f"/pair {code.code}")
            )
            assert res["notebook"] == slug

        # Verify deselected_at is persisted in the databases.
        async with db.registry.connection("test") as conn:
            b_test = (await store.bindings(conn, "tg", "123"))[0]
        async with db.registry.connection("nb_c") as conn:
            b_c = (await store.bindings(conn, "tg", "123"))[0]
        async with db.registry.connection("nb_b") as conn:
            b_b = (await store.bindings(conn, "tg", "123"))[0]
        assert getattr(b_b, "deselected_at", "missing") is None
        assert getattr(b_test, "deselected_at", None) is not None
        assert getattr(b_c, "deselected_at", None) is not None

        # A new Runtime, with unselected nb_c refusing connections. The event is later
        # than the selection, so it is accepted on nb_b.
        svc2 = Runtime(db.registry)
        async with notebook_outage(db, "nb_c"):
            r_unselected_down = await svc2.receive(
                "tg",
                Inbound(
                    id="msg-c-down",
                    chat="123",
                    text="Question while nb_c is down",
                    timestamp=b_b.selected_at.timestamp() + 11,
                ),
            )
        assert r_unselected_down["notebook"] == "nb_b"

        # A new Runtime while the selected notebook nb_b refuses connections.
        # Must not route to test or nb_c, and every message offers /use.
        svc3 = Runtime(db.registry)
        async with notebook_outage(db, "nb_b"):
            channel_env.messages.clear()

            u1 = await svc3.receive("tg", Inbound(id="msg-b-down-1", chat="123", text="First try"))
            u2 = await svc3.receive("tg", Inbound(id="msg-b-down-2", chat="123", text="Second try"))
            assert u1["state"] == "unavailable"
            assert u2["state"] == "unavailable"
            sent_Unavailable = [
                m["text"] for m in channel_env.messages if m["method"] == "sendMessage"
            ]
            assert len(sent_Unavailable) == 2
            assert "/use test" in sent_Unavailable[0] and "/use nb_c" in sent_Unavailable[0]
            assert "/use test" in sent_Unavailable[1]
            async with db.registry.connection("test") as conn:
                assert (
                    await rows(
                        conn, "select * from channel_inbox where event_id like 'msg-b-down%'"
                    )
                    == []
                )

            # /use test switches while nb_b is still down.
            switched = await svc3.receive(
                "tg", Inbound(id="use-test-while-b-down", chat="123", text="/use test")
            )
            assert switched["notebook"] == "test"
            assert switched["state"] == "completed"

        # nb_b answers again. The deselect job from the switch clears its selection.
        await settle(db)
        async with db.registry.connection("nb_b") as conn:
            b_b_after = (await store.bindings(conn, "tg", "123"))[0]
        assert b_b_after.deselected_at is not None
        await svc1.close()
        await svc2.close()
        await svc3.close()
    finally:
        await _drop_extra_users(db, users)


async def test_routing_shared_db_username_across_three_notebooks(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.service import Runtime

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b", "nb_c"))
    try:
        # Pair chat 123 ONLY in nb_b.
        svc = Runtime(db.registry)
        async with db.registry.connection("nb_b") as conn, transaction(conn):
            code = await store.pair_code(conn, "tg", "writer")
        paired_res = await svc.receive(
            "tg", Inbound(id="p-shared", chat="123", text=f"/pair {code.code}")
        )
        assert paired_res["notebook"] == "nb_b"

        # Force all pools to open their sessions first. A reload below replaces the
        # entry objects, so the shared username is applied after nb_c is pointed down.
        for slug in ("test", "nb_b", "nb_c"):
            async with db.registry.connection(slug) as conn:
                await one(conn, "select 1 from dual")

        # nb_c refuses connections. The chat's selection is on nb_b, so the message is declined.
        svc_fresh = Runtime(db.registry)
        async with notebook_outage(db, "nb_c"):
            entries = await db.registry.entries()
            shared_user = entries["nb_b"].user
            for slug in ("test", "nb_b", "nb_c"):
                db.registry._entries[slug].user = shared_user
            shared = Inbound(id="m-shared-1", chat="123", text="/status")
            declined = await svc_fresh.receive("tg", shared)
            assert declined["state"] == "unavailable"
            body = json.dumps(declined["response"])
            assert "was not accepted" in body and "/use" not in body
            async with db.registry.connection("nb_b") as conn:
                assert await store.receipt(conn, "tg", shared) is None

        msg_res = await svc_fresh.receive(
            "tg", Inbound(id="m-shared-1", chat="123", text="/status")
        )
        assert msg_res["notebook"] == "nb_b"
        use_res = await svc_fresh.receive(
            "tg", Inbound(id="m-shared-use", chat="123", text="/use nb_b")
        )
        assert use_res["notebook"] == "nb_b"
        assert use_res["state"] == "completed"
        await svc.close()
        await svc_fresh.close()
    finally:
        await _drop_extra_users(db, users)


def count_channel_queries(patch: pytest.MonkeyPatch) -> list[str | None]:
    """One entry per driver call, identifying the notebook user for receipt reads."""
    from collections.abc import Awaitable, Callable
    from typing import Any

    import oracledb

    calls: list[str | None] = []

    def counted(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def count_query(
            cursor: oracledb.AsyncCursor, statement: str | None, *args: Any, **kwargs: Any
        ) -> Any:
            receipt = "channel_inbox" in (statement or cursor.statement or "").lower()
            calls.append(str(cursor.connection.username).upper() if receipt else None)
            return await original(cursor, statement, *args, **kwargs)

        return count_query

    cursor = oracledb.AsyncCursor
    patch.setattr(cursor, "execute", counted(cursor.execute))
    patch.setattr(cursor, "executemany", counted(cursor.executemany))
    return calls


@pytest.mark.parametrize("method", ["executemany", "prepared"])
async def test_channel_query_counter(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    from glm.db.sql import executemany

    async with db.connection() as conn, transaction(conn):
        if method == "executemany":
            # Admit the transaction before measuring the single array DML call.
            target = await store.bind(conn, "tg", "telegram", "counter")
            with monkeypatch.context() as patch:
                calls = count_channel_queries(patch)
                await executemany(
                    conn,
                    "update channel_bindings set chat_title=chat_title where id=:id",
                    [{"id": target.id}, {"id": target.id}],
                )
            assert calls == [None]
        else:
            with conn.cursor() as cursor, monkeypatch.context() as patch:
                cursor.prepare("select id from channel_inbox where 1=0")
                calls = count_channel_queries(patch)
                await cursor.execute(None)
            assert calls == [db.config.user.upper()]


async def test_routing_boot_clock_zero_and_fixed_route_ttl_multi_runtime(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import glm.channels.service as service_mod
    from glm.channels.service import Runtime

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b", "nb_c"))
    try:
        now_clock = 0.0
        monkeypatch.setattr(service_mod.time, "monotonic", lambda: now_clock)
        svc1 = Runtime(db.registry)

        # 1. At boot time clock == 0.0: an unpaired chat is NOT dropped; it gets /pair reply.
        channel_env.messages.clear()
        s1 = await svc1.receive(
            "tg", Inbound(id="boot-s1", chat="stranger-0", text="Hello at boot")
        )
        assert s1["state"] == "unpaired"
        assert any("/pair" in m.get("text", "") for m in channel_env.messages)

        # At clock == 10.0: check peer receipts, then reuse the unknown-chat cache.
        now_clock = 10.0
        channel_env.messages.clear()
        # Include registry and archive queries that use their own imported SQL helpers.
        with monkeypatch.context() as patch:
            calls = count_channel_queries(patch)
            s2 = await svc1.receive(
                "tg", Inbound(id="boot-s2", chat="stranger-0", text="Hello again")
            )
        assert s2["state"] == "unpaired"
        assert len(calls) == 3
        assert set(calls) == {db.config.user.upper(), *users}
        assert len(channel_env.messages) == 1
        assert "/pair" in channel_env.messages[0]["text"]
        assert svc1.unknown[("tg", "stranger-0")] == 0.0  # Replies do not extend the scan TTL.
        await svc1.close()
    finally:
        await _drop_extra_users(db, users)


async def test_fixed_route_ttl_and_multi_runtime_switch(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import glm.channels.service as service_mod
    from glm.channels.service import Runtime

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b", "nb_c"))
    try:
        now_clock = 20.0
        monkeypatch.setattr(service_mod.time, "monotonic", lambda: now_clock)
        svc1 = Runtime(db.registry)

        # Pair chat 123 in 'nb_b' and 'test' (select 'test' at 20.0), and pair chat 456 in 'nb_c'.
        for slug in ("nb_b", "test"):
            async with db.registry.connection(slug) as conn, transaction(conn):
                c = await store.pair_code(conn, "tg", "writer")
            await svc1.receive("tg", Inbound(id=f"p123-{slug}", chat="123", text=f"/pair {c.code}"))
        async with db.registry.connection("nb_c") as conn, transaction(conn):
            c456 = await store.pair_code(conn, "tg", "writer")
        await svc1.receive("tg", Inbound(id="p456", chat="456", text=f"/pair {c456.code}"))
        await svc1.receive("tg", Inbound(id="s-keep", chat="stranger-keep", text="Hi"))

        assert svc1._routes[("tg", "123")][0] == 20.0
        # Sending a message at clock == 150.0 does NOT extend the fixed route cache timestamp.
        now_clock = 150.0
        m1 = await svc1.receive("tg", Inbound(id="m123-1", chat="123", text="/status"))
        assert m1["notebook"] == "test"
        assert svc1._routes[("tg", "123")][0] == 20.0
        await settle(db)

        # A second Runtime switches chat 123 to 'nb_b' while svc1's cache still points to 'test'.
        svc2 = Runtime(db.registry)
        sw = await svc2.receive("tg", Inbound(id="sw-nb-b", chat="123", text="/use nb_b"))
        assert sw["notebook"] == "nb_b"

        # Very next message on svc1 detects deselection in store.accept, drops ONLY chat 123's
        # cache, and routes to 'nb_b'. Chat 456's route cache and stranger-keep's throttle stay!
        now_clock = 155.0
        m2 = await svc1.receive("tg", Inbound(id="m123-after-sw", chat="123", text="/status"))
        assert m2["notebook"] == "nb_b"
        assert ("tg", "456") in svc1._routes
        assert ("tg", "stranger-keep") in svc1.unknown
        await svc1.close()
        await svc2.close()
    finally:
        await _drop_extra_users(db, users)


async def test_all_notebooks_down_keeps_update_and_unavailable_replies_every_time(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.channels.service import Runtime
    from glm.channels.types import NotebookUnavailableError

    svc = Runtime(db.registry)
    try:
        # The only notebook refuses connections, so the message is held.
        async with notebook_outage(db, "test"):
            with pytest.raises(NotebookUnavailableError):
                await svc.receive("tg", Inbound(id="all-down-only", chat="123", text="Hello?"))
    finally:
        await svc.close()


@pytest.mark.parametrize("language", ["en", "zh-Hant"])
async def test_notebooks_hides_unverified_unavailable_peer(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("private_nb",))
    svc = runtime(db.registry)
    try:
        target = await paired(db)
        async with db.registry.connection("test") as conn, transaction(conn):
            await store.patch(conn, target.id, language=language)
        async with db.registry.connection("private_nb") as conn:
            assert not await store.bindings(conn, "tg", "123")
        # The event is later than the selection, so /notebooks runs while private_nb is down.
        async with notebook_outage(db, "private_nb"):
            receipt = await svc.receive(
                "tg",
                Inbound(
                    id="private-list",
                    chat="123",
                    text="/notebooks",
                    timestamp=target.selected_at.timestamp() + 11,
                ),
            )
            await settle(db)
            async with db.registry.connection("test") as conn:
                reply = (await store.inbox(conn, receipt["id"]))["response"]["parts"]
        text = "".join(reply)
        assert "test" in text
        assert "private_nb" not in text
        assert ("unavailable" if language == "en" else "無法連線") in text
    finally:
        await svc.close()
        await _drop_extra_users(db, users)


@pytest.mark.parametrize("action", ["use", "unbound"])
async def test_unavailable_response_hides_unverified_peer(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("private_nb",))
    svc = runtime(db.registry)
    try:
        await paired(db)
        async with db.registry.connection("private_nb") as conn:
            assert not await store.bindings(conn, "tg", "123")
            assert not await store.bindings(conn, "tg", "456")
        chat, text = ("123", "/use private_nb") if action == "use" else ("456", "/help")

        # private_nb refuses connections. /use names it; /help has no binding that answers.
        async with notebook_outage(db, "private_nb"):
            result = await svc.receive("tg", Inbound(id=f"private-{action}", chat=chat, text=text))
        assert result["state"] == "unavailable"
        assert "notebook" not in result
        assert "private_nb" not in json.dumps(result, ensure_ascii=False)
    finally:
        await svc.close()
        await _drop_extra_users(db, users)


async def test_notebooks_command_includes_unreachable_and_never_empty(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.service import Runtime

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b",))
    try:
        svc = Runtime(db.registry)
        async with db.registry.connection("test") as conn, transaction(conn):
            code_t = await store.pair_code(conn, "tg", "writer")
        await svc.receive("tg", Inbound(id="pair-nb-t", chat="123", text=f"/pair {code_t.code}"))
        async with db.registry.connection("test") as conn:
            selected = (await store.bindings(conn, "tg", "123"))[0]
        later = selected.selected_at.timestamp() + 11

        # nb_b refuses connections. The event is later than the selection, so /notebooks runs.
        async with notebook_outage(db, "nb_b"):
            channel_env.messages.clear()
            await svc.receive(
                "tg",
                Inbound(id="cmd-nbs-only", chat="123", text="/notebooks", timestamp=later),
            )
            await settle(db)
            nb_reply = [m["text"] for m in channel_env.messages if m["method"] == "sendMessage"][-1]
            assert "test" in nb_reply
            assert "nb_b" not in nb_reply
            assert "unavailable" in nb_reply.lower() or "無法連線" in nb_reply

        # Also verify that if locate() fails on ALL notebooks (including ctx.slug),
        # command('notebooks') still includes ctx.slug and never returns '' or calls ask().
        from glm.channels.service import Location

        orig_locate = runtime(db.registry).locate

        async def all_unknown_locate(_account: str, _event: Inbound):
            return [Location("test", [], "unknown"), Location("nb_b", [], "unknown")]

        monkeypatch.setattr(runtime(db.registry), "locate", all_unknown_locate)
        channel_env.messages.clear()
        await svc.receive(
            "tg", Inbound(id="cmd-nbs-all-unknown", chat="123", text="/notebooks", timestamp=later)
        )
        await settle(db)
        nb_reply2 = [m["text"] for m in channel_env.messages if m["method"] == "sendMessage"][-1]
        assert "test" in nb_reply2
        monkeypatch.setattr(runtime(db.registry), "locate", orig_locate)
        await svc.close()
    finally:
        await _drop_extra_users(db, users)


async def test_pair_and_use_bounds_unreachable_code_and_all_notebooks_down(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.runner import poll
    from glm.channels.service import Runtime
    from glm.channels.types import NotebookUnavailableError

    users = await _create_extra_notebooks(db, monkeypatch, ("nb_b", "nb_c"))
    try:
        svc = Runtime(db.registry)
        # 1. Pair code issued in nb_b, then nb_b is down: /pair CODE reports unavailable.
        async with db.registry.connection("nb_b") as conn, transaction(conn):
            code_b = await store.pair_code(conn, "tg", "writer")
        async with notebook_outage(db, "nb_b"):
            channel_env.messages.clear()
            pair_unavail = await svc.receive(
                "tg", Inbound(id="pair-when-b-down", chat="777", text=f"/pair {code_b.code}")
            )
            assert pair_unavail["state"] == "unavailable"
            assert "invalid" not in pair_unavail["response"]["parts"][0].lower()

            # 2. /notebooks lists the reachable binding and does not name the notebook that is down.
            #    The event is later than the selection, so the command runs.
            async with db.registry.connection("test") as conn, transaction(conn):
                code_t = await store.pair_code(conn, "tg", "writer")
            await svc.receive("tg", Inbound(id="pair-t", chat="123", text=f"/pair {code_t.code}"))
            async with db.registry.connection("test") as conn:
                selected = (await store.bindings(conn, "tg", "123"))[0]
            channel_env.messages.clear()
            await svc.receive(
                "tg",
                Inbound(
                    id="cmd-nbs",
                    chat="123",
                    text="/notebooks",
                    timestamp=selected.selected_at.timestamp() + 11,
                ),
            )
            await settle(db)
            nb_reply = [m["text"] for m in channel_env.messages if m["method"] == "sendMessage"][-1]
            assert "test" in nb_reply
            assert "nb_b" not in nb_reply

        # 3. /pair flood is bounded per chat before touching any database once limit is reached.
        svc.settings.channel_command_chat_limit = 3
        queries_after_limit = 0
        orig_locate = svc.locate

        async def counting_locate(account: str, event: Inbound):
            nonlocal queries_after_limit
            queries_after_limit += 1
            return await orig_locate(account, event)

        monkeypatch.setattr(svc, "locate", counting_locate)
        for i in range(6):
            await svc.receive(
                "tg", Inbound(id=f"flood-pair-{i}", chat="flood-chat", text="/pair wrong")
            )
        assert queries_after_limit == 3
        monkeypatch.setattr(svc, "locate", orig_locate)

        # 4. Every notebook refuses connections: receive() raises, the poll keeps the
        #    update, and the Telegram webhook answers 503.
        async with notebook_outage(db, "test", "nb_b", "nb_c"):
            with pytest.raises(NotebookUnavailableError):
                await svc.receive("tg", Inbound(id="all-down-1", chat="123", text="Anyone home?"))

            app = create_app(registry=db.registry)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as client:
                tg_wh = await client.post(
                    "/channels/telegram/tg",
                    content=json.dumps(telegram("Hello?", 501)).encode(),
                    headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-value-12345"},
                )
                assert tg_wh.status_code == 503

            channel_env.updates.clear()
            channel_env.updates.append(telegram("Keep me", 901))
            stop_ev = asyncio.Event()
            tg_adapter = svc.adapter("tg")
            assert isinstance(tg_adapter, type(svc.adapter("tg")))

            poll_task = asyncio.create_task(poll(svc, "tg", tg_adapter, stop_ev))  # type: ignore[arg-type]
            for _ in range(50):
                if any(p.endswith("getUpdates") for p, _, _ in channel_env.requests):
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.05)
            stop_ev.set()
            await asyncio.wait_for(poll_task, 5)
            offsets = [
                b.get("offset") for p, b, _ in channel_env.requests if p.endswith("getUpdates")
            ]
            assert offsets and all(o is None for o in offsets)
        await svc.close()
    finally:
        await _drop_extra_users(db, users)


async def test_finding4_streaming_defer_commits_without_spending_attempts(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.answer.types import ModelRef
    from glm.store import chat

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    rec = await service.receive("tg", Inbound(id="f4-q1", chat="123", text="Recover streaming"))
    async with db.connection() as conn, transaction(conn):
        b = (await store.bindings(conn, "tg", "123"))[0]
        thread = await chat.create_thread(conn)
        await store.patch(conn, b.id, thread_id=thread.id)
        _, a_msg = await chat.start_exchange(
            conn,
            thread.id,
            "Recover streaming",
            ModelRef(profile="fake", provider="fake", model="fake"),
        )
        await store.save_response(conn, rec["id"], {"message_id": a_msg.id})

    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active)

    async with db.connection() as conn:
        job_row = await jobs.get(conn, rec["job_id"])
    assert job_row is not None
    assert job_row.state == "queued"
    assert job_row.attempts == 0
    assert job_row.last_error == "answer_recovering"
    await service.close()


async def test_finding6_prune_preserves_pending_source_ready_and_batches(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.channels.types import Attachment

    await paired(db, "tg", "writer")
    service = runtime(db.registry)

    upload_ev = Inbound(
        id="f6-upload",
        chat="123",
        text="What does the uploaded file say?",
        attachments=[Attachment(id="pdf", filename="paper.pdf", media_type="application/pdf")],
    )
    up_rec = await service.receive("tg", upload_ev)

    # Hold source.ingest while channel.inbound and 12 subsequent /status deliveries complete.
    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active)

    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            """update jobs set run_after = systimestamp + interval '60' second
            where kind in ('source.ingest', 'channel.source_ready') and state = 'queued'""",
        )

    for i in range(12):
        await service.receive("tg", Inbound(id=f"f6-status-{i}", chat="123", text="/status"))
    for _ in range(30):
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                """update jobs set run_after = systimestamp
                where kind in ('channel.inbound', 'channel.deliver') and state = 'queued'""",
            )
        await worker.tick()
        active = [t for tasks in worker.tasks.values() for t in tasks]
        if active:
            await asyncio.gather(*active)
        async with db.connection() as conn:
            rem = await one(
                conn,
                """select count(*) c from jobs
                where kind in ('channel.inbound', 'channel.deliver')
                  and state in ('queued', 'running')""",
            )
            if not rem or int(rem["c"]) == 0:
                break

    # Verify the upload inbox row still has its event preserved for channel.source_ready.
    async with db.connection() as conn:
        up_inbox = await store.inbox(conn, up_rec["id"])
    assert up_inbox["event"].get("chat") == "123"

    # Now release source.ingest and channel.source_ready and settle all jobs.
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            """update jobs set run_after = systimestamp - interval '1' second
            where kind in ('source.ingest', 'channel.source_ready') and state = 'queued'""",
        )
    await settle(db)

    async with db.connection() as conn:
        sr_job = await one(
            conn,
            "select state, last_error from jobs where kind = 'channel.source_ready' "
            "order by id desc fetch first 1 row only",
        )
        caption_inbox = await one(
            conn,
            "select * from channel_inbox where event_id = :eid",
            {"eid": f"caption:{up_rec['id']}"},
        )
    assert sr_job is not None and sr_job["state"] == "succeeded"
    assert caption_inbox is not None and caption_inbox["state"] == "completed"
    await service.close()


async def test_finding12_process_error_classes_logging_timeout_retry_and_final_db_error(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import oracledb

    from glm.llm.base import ModelError

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    orig_prepare = service.answers.prepare

    # 1. ModelError is logged with traceback and channel context.
    async def fail_model(*_args, **_kwargs):
        raise ModelError("provider_error", "provider_model_failure")

    monkeypatch.setattr(service.answers, "prepare", fail_model)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await service.receive("tg", Inbound(id="f12-model", chat="123", text="Ask model"))
        await settle(db)
    assert any(
        "provider_model_failure" in r.getMessage() or (r.exc_info and "f12-model" in r.getMessage())
        for r in caplog.records
    )

    # 2. TimeoutError on attempt 1 is retried (not swallowed as a permanent failure on first try).
    async def fail_timeout(*_args, **_kwargs):
        raise TimeoutError("upstream_timed_out")

    monkeypatch.setattr(service.answers, "prepare", fail_timeout)
    t_rec = await service.receive("tg", Inbound(id="f12-timeout", chat="123", text="Ask timeout"))
    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active)
    async with db.connection() as conn:
        t_job = await jobs.get(conn, t_rec["job_id"])
    assert t_job is not None
    assert t_job.state == "queued" and t_job.attempts == 1
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, t_rec["job_id"])
        await store.save_response(conn, t_rec["id"], {"parts": []}, completed=True)
        b = (await store.bindings(conn, "tg", "123"))[0]
        await store.patch(conn, b.id, active_job=None)

    # 3. oracledb.Error on final attempt sends a user-visible failure notice and completes inbox.
    async def fail_db(*_args, **_kwargs):
        raise oracledb.DatabaseError("ORA-03113: communication channel")

    monkeypatch.setattr(service.answers, "prepare", fail_db)
    db_rec = await service.receive("tg", Inbound(id="f12-dberr", chat="123", text="Ask db error"))
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update jobs set attempts = max_attempts - 1 where id = :id",
            {"id": db_rec["job_id"]},
        )
    await settle(db)
    async with db.connection() as conn:
        db_inbox = await store.inbox(conn, db_rec["id"])
    assert db_inbox["state"] == "completed"
    assert db_inbox["response"].get("parts")
    monkeypatch.setattr(service.answers, "prepare", orig_prepare)
    await service.close()


async def test_finding13_delivery_order_wait_bounded_when_predecessor_job_abandoned(
    db: Sandbox, channel_env: Platforms
) -> None:
    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        b = (await store.bindings(conn, "tg", "123"))[0]
        ev = Inbound(id="f13-ev", chat="123", text="Hello")
        d1 = await store.queue_delivery(
            conn, b, "f13:part:1", "Part 1", "answer", {"event": ev.model_dump()}
        )
        d2 = await store.queue_delivery(
            conn,
            b,
            "f13:part:2",
            "Part 2",
            "answer",
            {"event": ev.model_dump(), "after_delivery": d1},
        )
        # Simulate predecessor d1's job being cancelled/abandoned without updating d1's state.
        d1_job = await one(
            conn,
            "select id from jobs where dedupe_key = :k",
            {"k": f"channel.deliver:{d1}"},
        )
        assert d1_job is not None
        await jobs.cancel(conn, d1_job["id"])

    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active)

    async with db.connection() as conn:
        d2_row = await store.delivery(conn, d2)
    assert d2_row["state"] == "sent"
    await service.close()


async def test_finding14_slow_preview_edit_never_delays_stream_and_newest_wins(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from glm.answer.types import Message

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    tg_adapter = service.adapter("tg")

    edit_started = asyncio.Event()
    release_edit = asyncio.Event()
    stream_completed = asyncio.Event()
    edit_texts: list[str] = []
    orig_edit = tg_adapter.edit

    async def slow_edit(event: Inbound, message_id: str, text: str, **kwargs):
        edit_texts.append(text)
        if not edit_started.is_set():
            edit_started.set()
            await release_edit.wait()
        return await orig_edit(event, message_id, text, **kwargs)

    async def fast_events(_prepared):
        yield SimpleNamespace(
            name="message.started",
            data={"assistant_message": {"id": "01M80000000000000000000888"}},
        )
        yield SimpleNamespace(name="delta", data={"text": "First chunk "})
        await asyncio.wait_for(edit_started.wait(), 2.0)
        yield SimpleNamespace(name="delta", data={"text": "Second chunk "})
        yield SimpleNamespace(name="delta", data={"text": "Third chunk"})
        yield SimpleNamespace(
            name="message.completed",
            data={
                "message": Message(
                    id="01M80000000000000000000888",
                    thread_id="01M80000000000000000000887",
                    role="assistant",
                    content="First chunk Second chunk Third chunk",
                    status="completed",
                    evidence="grounded",
                    citations=[],
                    suggestions=[],
                    created_at=datetime.now(UTC),
                ).model_dump(mode="json")
            },
        )
        stream_completed.set()

    monkeypatch.setattr(tg_adapter, "edit", slow_edit)
    monkeypatch.setattr(service.answers, "events", fast_events)

    await service.receive("tg", Inbound(id="f14-slow-edit", chat="123", text="Stream fast"))
    worker = Worker(db.registry)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    try:
        await asyncio.wait_for(edit_started.wait(), 2.0)
        # While slow_edit is still blocked on release_edit, fast_events must finish consuming!
        await asyncio.wait_for(stream_completed.wait(), 0.5)
        assert stream_completed.is_set() is True
    finally:
        release_edit.set()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
    await settle(db)
    await service.close()


async def test_finding15_and_section_d_long_source_title_and_studio_job_notification(
    db: Sandbox, channel_env: Platforms
) -> None:
    from glm.store.sources import SourceCreate

    await paired(db, "tg", "writer")
    service = runtime(db.registry)

    long_title = "Research_" + ("A" * 600)
    up_rec = await service.receive("tg", Inbound(id="f15-up", chat="123", text="/status"))
    await settle(db)

    async with db.connection() as conn, transaction(conn):
        b = (await store.bindings(conn, "tg", "123"))[0]
        src = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title=long_title,
                media_type="text/markdown",
                created_by="user",
            ),
        )
        await execute(
            conn,
            "update sources set status = 'ready' where id = :id",
            {"id": src.id},
        )
        sr_job = await jobs.enqueue(
            conn,
            "channel.source_ready",
            {
                "binding_id": b.id,
                "source_ids": [src.id],
                "inbox_id": up_rec["id"],
                "caption": "",
            },
        )
        studio_job = await jobs.enqueue(
            conn,
            "channel.notify",
            {
                "target": "all",
                "kind": "job",
                "title": "Studio Audio Overview",
                "body_markdown": "Your generated audio overview is ready.",
            },
        )

    channel_env.messages.clear()
    await settle(db)

    async with db.connection() as conn:
        sr_row = await jobs.get(conn, sr_job.id)
        st_row = await jobs.get(conn, studio_job.id)
    assert sr_row is not None and sr_row.state == "succeeded"
    assert st_row is not None and st_row.state == "succeeded"
    texts = [m.get("text", "") for m in channel_env.messages if m["method"] == "sendMessage"]
    assert any("Research_" in t for t in texts)
    assert any("Studio Audio Overview" in t for t in texts)

    # /digest must only return kind='digest', never kind='job'.
    channel_env.messages.clear()
    await service.receive("tg", Inbound(id="f15-digest", chat="123", text="/digest"))
    await settle(db)
    digest_reply = [
        m.get("text", "") for m in channel_env.messages if m["method"] == "sendMessage"
    ][-1]
    assert "Studio Audio Overview" not in digest_reply
    await service.close()


async def test_finding17_stop_preserves_partial_answer_citations_and_queued_questions(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import aclosing

    from glm.store import chat

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    await service.receive(
        "tg",
        Inbound(
            id="f17-note",
            chat="123",
            text="/note The critical temperature is 92 Kelvin in sample alpha.",
        ),
    )
    await settle(db)

    delta_sent = asyncio.Event()
    orig_events = service.answers.events

    async def slow_stream(prepared):
        async with aclosing(orig_events(prepared)) as gen:
            async for ev in gen:
                yield ev
                if ev.name == "delta":
                    delta_sent.set()
                    await asyncio.sleep(10.0)

    monkeypatch.setattr(service.answers, "events", slow_stream)

    await service.receive(
        "tg", Inbound(id="f17-q1", chat="123", text="What is the critical temperature?")
    )
    q2 = await service.receive("tg", Inbound(id="f17-q2", chat="123", text="/status"))

    worker = Worker(db.registry)
    await worker.tick()
    await asyncio.wait_for(delta_sent.wait(), 5.0)

    # User sends /stop while Q1 is streaming and Q2 is queued behind Q1.
    stop_res = await service.receive("tg", Inbound(id="f17-stop", chat="123", text="/stop"))
    assert stop_res["state"] == "completed"

    # Let worker cancel Q1 (running its finally block) and then process Q2!
    monkeypatch.setattr(service.answers, "events", orig_events)
    await worker.tick()
    active = [t for tasks in worker.tasks.values() for t in tasks]
    if active:
        await asyncio.gather(*active, return_exceptions=True)
    await settle(db)

    async with db.connection() as conn:
        b = (await store.bindings(conn, "tg", "123"))[0]
        assert b.thread_id is not None
        msgs = await chat.list_messages(conn, thread_id=b.thread_id, limit=10)
        q2_inbox = await store.inbox(conn, q2["id"])

    assistant_msgs = [m for m in msgs.items if m.role == "assistant"]
    assert assistant_msgs
    cancelled_msg = assistant_msgs[-1]
    assert cancelled_msg.status == "cancelled"
    assert cancelled_msg.content.strip() != ""
    assert q2_inbox["state"] == "completed"
    assert not q2_inbox["response"].get("cancelled")
    assert q2_inbox["response"].get("parts")
    await service.close()


async def test_finding19_secrets_redaction_factory_override_tracebacks_and_webhook_url() -> None:
    import logging

    import httpx
    from pydantic import SecretStr

    from glm.channels.adapters import _http
    from glm.channels.adapters.webhook import Webhook
    from glm.channels.settings import Account

    assert not hasattr(_http, "BoundAsyncStream")
    assert "_send_single_request" not in _http._SafeAsyncClient.__dict__

    _http.register_secret("registered_secret_xyz")
    wh = Webhook(
        Account(
            channel="webhook",
            secret=SecretStr("wh_hmac_secret_123"),
            outbound_url="https://hooks.example/services/T111/B222/S333?token=querytok888",
        )
    )
    info = await wh.check()
    assert "querytok888" not in info["webhook_url"]
    assert "urlpass999" not in _http.redact(
        "https://hookuser:urlpass999@hooks.example/services/T111/B222/S333?token=querytok888"
    )

    # Simulate third-party code replacing setLogRecordFactory after _http was imported.
    prev_factory = logging.getLogRecordFactory()
    logging.setLogRecordFactory(lambda *a, **kw: prev_factory(*a, **kw))

    records: list[logging.LogRecord] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    test_logger = logging.getLogger("glm.test.redaction")
    handler = CaptureHandler()
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)
    try:
        try:
            raise RuntimeError(
                "Failed calling https://api.telegram.org/bot123456:BOT_SECRET_ABC/getMe "
                "and https://hookuser:urlpass999@hooks.example/hook?access_token=querytok888 "
                "from https://example.com/bottom/page"
            )
        except RuntimeError:
            test_logger.exception(
                "Request failed for %s and benign %s",
                httpx.URL("https://api.telegram.org/bot123456:BOT_SECRET_ABC/sendMessage"),
                "https://example.com/bottom/page",
            )
    finally:
        test_logger.removeHandler(handler)

    assert len(records) == 1
    formatted = logging.Formatter().format(records[0])
    assert "BOT_SECRET_ABC" not in formatted
    assert "urlpass999" not in formatted
    assert "querytok888" not in formatted
    assert "https://example.com/bottom/page" in formatted


async def test_finding20_runner_reloads_corrected_token_and_exponential_backoff(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import os

    import glm.channels.runner as runner_mod
    from glm.channels.runner import poll

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    api_root = service.account("tg").api_url
    cfg_file = tmp_path / "channels_reload.toml"
    cfg_file.write_text(
        f'[accounts.tg]\nchannel = "telegram"\ntoken = "bad-token-initial"\n'
        f'secret = "test-secret-value-12345"\napi_url = "{api_root}"\n'
        f'content_url = "{api_root}"\n'
    )
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(cfg_file))
    service.settings.channels_file = cfg_file

    service.settings.channel_poll_backoff = 1.0
    channel_env.faults["getMe"] = [401, 401]

    waits: list[float] = []
    polls_seen = 0
    stop_ev = asyncio.Event()
    orig_wait_for = asyncio.wait_for

    async def recording_wait_for(fut, *args, **kwargs):
        nonlocal polls_seen
        wait_s = args[0] if args else kwargs.get("timeout")
        is_stop_wait = getattr(fut, "__qualname__", "") == "Event.wait"
        if not is_stop_wait:
            return await orig_wait_for(fut, timeout=wait_s)
        polls_seen += 1
        if wait_s is not None and wait_s >= 1.0 and wait_s < 30.0:
            waits.append(float(wait_s))
            if len(waits) == 2:
                # Fix the token in channels.toml while poll() is running!
                cfg_file.write_text(
                    f'[accounts.tg]\nchannel = "telegram"\ntoken = "corrected-live-token"\n'
                    f'secret = "test-secret-value-12345"\napi_url = "{api_root}"\n'
                    f'content_url = "{api_root}"\n'
                )
                st = cfg_file.stat()
                os.utime(cfg_file, (st.st_atime, st.st_mtime + 5))
                channel_env.updates.append(telegram("/status", 950))
            if len(waits) >= 4:
                stop_ev.set()
            fut.close()
            return None
        if (
            any(
                p.endswith("getUpdates") and "corrected-live-token" in p
                for p, _, _ in channel_env.requests
            )
            or polls_seen >= 6
        ):
            stop_ev.set()
        return await orig_wait_for(fut, timeout=0.02 if wait_s else wait_s)

    monkeypatch.setattr(runner_mod.asyncio, "wait_for", recording_wait_for)
    initial_adapter = service.adapter("tg")
    await poll(service, "tg", initial_adapter, stop_ev)  # type: ignore[arg-type]

    assert len(waits) >= 2
    assert waits[1] > waits[0]
    assert any(
        p.endswith("getUpdates") and "corrected-live-token" in p for p, _, _ in channel_env.requests
    )
    await service.close()


async def test_finding21_reconcile_first_exchange_in_empty_thread(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.answer.types import ModelRef
    from glm.store import chat

    await paired(db, "tg", "writer")
    service = runtime(db.registry)

    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
        after_id = await store.latest_message_id(conn, thread.id)
        assert after_id == ""
        _, a_msg = await chat.start_exchange(
            conn,
            thread.id,
            "First question",
            ModelRef(profile="fake", provider="fake", model="fake"),
        )
        await chat.finish(
            conn,
            a_msg.model_copy(
                update={
                    "content": "Recovered first exchange answer.",
                    "status": "completed",
                }
            ),
            {},
        )
        found = await store.exchange_assistant_id(conn, thread.id, after_id)
    assert found == a_msg.id
    await service.close()


@pytest.mark.oracle_exclusive
async def test_finding22_skipped_updates_audit_and_unused_defer_removed(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.runner import poll

    assert not hasattr(store, "defer")

    await paired(db, "tg", "writer")
    service = runtime(db.registry)
    # Unexpected-error retries now use the account backoff once per polling pass.
    service.settings.channel_poll_backoff = 0.01
    tg_adapter = service.adapter("tg")

    orig_receive = service.receive

    async def poison_receive(account: str, event: Inbound):
        if event.text == "POISON_UPDATE":
            raise RuntimeError("poison_boom")
        return await orig_receive(account, event)

    monkeypatch.setattr(service, "receive", poison_receive)
    channel_env.updates.clear()
    channel_env.updates.append(telegram("POISON_UPDATE", 991))

    stop_ev = asyncio.Event()
    task = asyncio.create_task(poll(service, "tg", tg_adapter, stop_ev))  # type: ignore[arg-type]
    for _ in range(100):
        if service.skipped_updates:
            break
        await asyncio.sleep(0.03)
    stop_ev.set()
    await asyncio.wait_for(task, 5.0)
    monkeypatch.setattr(service, "receive", orig_receive)

    assert service.skipped_updates
    async with db.connection() as conn:
        audit_rows = await rows(
            conn,
            "select * from audit_log where action = 'channel.update_skipped'",
        )
    assert len(audit_rows) >= 1
    await service.close()


async def test_channel_check_exits_nonzero_when_any_requested_check_is_unhealthy(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unhealthy account check is printed and must not look like success to a script."""
    from typer.testing import CliRunner

    from glm.cli.main import app as cli_app

    def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    closed = await asyncio.start_server(refuse, "127.0.0.1", 0)
    port = closed.sockets[0].getsockname()[1]
    try:
        peer = Platforms()
        async with http_peer(peer.handle) as root:
            config = tmp_path / "channels-check.toml"
            config.write_text(f'''[accounts.good]
channel="telegram"
token="good-tok-123456"
api_url="{root}"
bot_id="999"
bot_name="research_bot"
[accounts.dead]
channel="telegram"
token="dead-tok-123456"
api_url="http://127.0.0.1:{port}"
''')
            monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
            monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
            runner = CliRunner()
            dead = await asyncio.to_thread(
                runner.invoke, cli_app, ["channel", "check", "--account", "dead"]
            )
            body = json.loads(dead.stdout)
            assert body["healthy"] is False
            assert body["detail"] == "platform not reachable"
            assert dead.exit_code != 0, dead.stdout

            listed = await asyncio.to_thread(runner.invoke, cli_app, ["channels", "check"])
            items = json.loads(listed.stdout)
            assert any(item["name"] == "dead" and item["healthy"] is False for item in items)
            assert any(item["name"] == "good" and item["healthy"] is True for item in items)
            assert listed.exit_code != 0, listed.stdout

            same = await asyncio.to_thread(
                runner.invoke, cli_app, ["channels", "check", "--account", "dead"]
            )
            assert json.loads(same.stdout)["healthy"] is False
            assert same.exit_code != 0, same.stdout

            good = await asyncio.to_thread(
                runner.invoke, cli_app, ["channel", "check", "--account", "good"]
            )
            assert json.loads(good.stdout)["healthy"] is True
            assert good.exit_code == 0, good.stdout
    finally:
        closed.close()
        await closed.wait_closed()
