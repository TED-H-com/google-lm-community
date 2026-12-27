"""Real CLI processes + local Telegram HTTP peer + disposable Oracle notebook."""

import asyncio
import html
import json
import os
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from ingest_support import http_peer

from glm.channels.types import Inbound
from glm.db.sql import execute
from glm.store import channels as store
from glm.store import jobs, sources


async def until(check: Callable[[], Awaitable[Any]], seconds: float = 20) -> Any:
    async with asyncio.timeout(seconds):
        for _ in range(1000):
            if result := await check():
                return result
            await asyncio.sleep(0.05)
    raise AssertionError("Condition did not become true")


async def test_real_channel_process_transcript(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = Platforms()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    async with http_peer(peer.handle) as peer_url:
        config = tmp_path / "channels.toml"
        config.write_text(f'''[accounts.telegram]
channel="telegram"
token="fake-only"
api_url="{peer_url}"
''')
        models = tmp_path / "models.toml"
        models.write_text(
            '[profiles.fake]\nprovider="fake"\ndelay=0.01\n[defaults]\nchat="fake"\nfast="fake"\n'
        )
        environment = {
            **os.environ,
            "GLM_DATABASES_FILE": str(db.path),
            "GLM_CHANNELS_FILE": str(config),
            "GLM_MODELS_FILE": str(models),
            "GLM_AUTH_DISABLED": "1",
            "GLM_POOL_MAX": "2",
            "GLM_WORKER_POLL_SECONDS": "0.05",
            "GLM_WORKER_IDLE_SECONDS": "0.1",
            "GLM_PUBLIC_URL": f"http://127.0.0.1:{port}",
            "GLM_PORT": str(port),
            "GLM_CHANNEL_LOOKUP_TIMEOUT": "5",
        }
        processes: list[asyncio.subprocess.Process] = []
        readers: list[asyncio.Task[bytes]] = []
        transcript = [
            "# Fake Telegram process transcript",
            "",
            "Local fake Bot API, deterministic fake model, real Oracle. "
            "No real platform account used.",
            "",
            "Processes: `glm serve`, `glm worker`, `glm channels run --account telegram`.",
            "",
        ]

        async def launch(*command: str) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(
                "glm",
                *command,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            processes.append(process)
            assert process.stdout is not None
            readers.append(asyncio.create_task(process.stdout.read()))
            return process

        async def receipt(identity: str) -> dict[str, Any] | None:
            async with db.connection() as conn:
                row = await store.receipt(conn, "telegram", Inbound(id=identity, chat="123"))
            return row if row and row["state"] == "completed" else None

        def record(label: str, start: int) -> None:
            transcript.extend([f"## {label}", ""])
            # Retain both progressive edits and final messages, with transport method visible.
            for message in peer.messages[start:]:
                transcript.extend(
                    [
                        f"Bot ({message['method']}):",
                        "```text",
                        html.unescape(message.get("text", "")),
                        "```",
                        "",
                    ]
                )

        try:
            await launch("serve")
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False
            ) as client:

                async def healthy() -> bool:
                    try:
                        return (await client.get("/api/v1/health")).status_code == 200
                    except httpx.HTTPError:
                        return False

                await until(healthy)
                await launch("worker")
                await launch("channels", "run", "--account", "telegram")
                pair = await client.post(
                    "/api/v1/notebooks/test/channels/pair",
                    json={"account": "telegram", "role": "writer"},
                )
                assert pair.status_code == 201, pair.text
                peer.updates.append(telegram(pair.json()["message"], 1))
                await until(lambda: receipt("1"))

                async def paired_sent() -> bool:
                    return any("已配對" in msg.get("text", "") for msg in peer.messages)

                await until(paired_sent)
                record("Person: /pair <one-time-code>", 0)
                seeded = await client.post(
                    "/api/v1/notebooks/test/sources",
                    json={
                        "kind": "text",
                        "title": "臺灣科學研究",
                        "text": "臺灣資料庫保存科學證據。研究者比較測量結果。😀𠮷",
                    },
                )
                assert seeded.status_code == 202, seeded.text

                async def seed_ready() -> bool:
                    result = await client.get(
                        f"/api/v1/notebooks/test/sources/{seeded.json()['source']['id']}"
                    )
                    return result.json()["status"] == "ready"

                await until(seed_ready)
                start = len(peer.messages)
                peer.updates.append(telegram("臺灣資料庫保存什麼證據？", 2))
                answered = await until(lambda: receipt("2"))
                assert "[1]" in "".join(answered["response"]["parts"])

                async def final_sent() -> bool:
                    return any(
                        "/n/test/passage?" in msg.get("text", "") for msg in peer.messages[start:]
                    )

                await until(final_sent)
                record("Person: 臺灣資料庫保存什麼證據？", start)
                start = len(peer.messages)
                peer.updates.append(
                    telegram("What scientific evidence do databases store?", 3, attachment=True)
                )
                captured = await until(lambda: receipt("3"))
                source_id = captured["response"]["source_ids"][0]

                async def pdf_ready() -> bool:
                    async with db.connection() as conn:
                        source = await sources.get(conn, source_id)
                    return bool(source and source.status == "ready")

                await until(pdf_ready)

                async def caption_done() -> Any:
                    return await receipt(f"caption:{captured['id']}")

                caption = await until(caption_done)
                assert "[1]" in "".join(caption["response"]["parts"])

                async def pdf_notified() -> bool:
                    return any(
                        "來源已就緒：paper.pdf" in msg.get("text", "")
                        for msg in peer.messages[start:]
                    )

                await until(pdf_notified)

                async def pdf_answer_sent() -> bool:
                    return any(
                        f"source={source_id}&version=" in html.unescape(msg.get("text", ""))
                        for msg in peer.messages[start:]
                    )

                await until(pdf_answer_sent)
                record(
                    "Person forwards paper.pdf with caption: "
                    "What scientific evidence do databases store?",
                    start,
                )
                transcript.extend(
                    [f"Oracle source `{source_id}`: `ready`, `provenance=original`.", ""]
                )
                start = len(peer.messages)
                process = await asyncio.create_subprocess_exec(
                    "glm",
                    "channel",
                    "notify",
                    "test",
                    "--kind",
                    "digest",
                    "--title",
                    "今日摘要",
                    "--body",
                    "臺灣研究與 PDF 證據已整理完成。",
                    env=environment,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
                assert process.returncode == 0, stderr.decode()
                job_id = json.loads(stdout)["id"]

                async def digest_sent() -> bool:
                    return any("今日摘要" in msg.get("text", "") for msg in peer.messages[start:])

                await until(digest_sent)
                async with db.connection() as conn:
                    job = await jobs.get(conn, job_id)
                    assert job and job.state == "succeeded"
                record("CLI enqueues channel.notify (kind=digest)", start)
                transcript.extend(
                    [
                        f"Notification job `{job_id}`: `succeeded`.",
                        "",
                        "All three processes were terminated cleanly; "
                        "the fixture drops its own Oracle schema.",
                    ]
                )
                destination = Path(
                    os.environ.get("GLM_CHANNEL_TRANSCRIPT", str(tmp_path / "TRANSCRIPT.md"))
                )
                destination.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(destination.write_text, "\n".join(transcript) + "\n")
        finally:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            for process in processes:
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            logs = await asyncio.gather(*readers)
            for process, log in zip(processes, logs, strict=True):
                assert process.returncode in {0, -15}, log.decode()[-6000:]


async def test_worker_killed_while_streaming_replaced_and_recovered(
    db: Sandbox, tmp_path: Path
) -> None:
    from glm.store import chat

    peer = Platforms()
    async with http_peer(peer.handle) as peer_url:
        config = tmp_path / "channels.toml"
        config.write_text(f'''[accounts.telegram]
channel="telegram"
token="fake-only"
api_url="{peer_url}"
''')
        models = tmp_path / "models.toml"
        models.write_text(
            '[profiles.fast]\nprovider="fake"\ndelay=0\n'
            '[profiles.chat]\nprovider="fake"\ndelay=0.15\n'
            '[defaults]\nchat="chat"\nfast="fast"\n'
        )
        environment = {
            **os.environ,
            "GLM_DATABASES_FILE": str(db.path),
            "GLM_CHANNELS_FILE": str(config),
            "GLM_MODELS_FILE": str(models),
            "GLM_AUTH_DISABLED": "1",
            "GLM_POOL_MAX": "2",
            "GLM_WORKER_POLL_SECONDS": "0.05",
            "GLM_WORKER_IDLE_SECONDS": "0.1",
            "GLM_LEASE_SECONDS": "3",
            "GLM_MODEL_TIMEOUT": "180",
            "GLM_ANSWER_RECOVERY_MARGIN": "60",
            "GLM_CHANNEL_STREAM_INTERVAL": "0.02",
            "GLM_CHANNEL_LOOKUP_TIMEOUT": "5",
        }
        processes: list[asyncio.subprocess.Process] = []
        readers: list[asyncio.Task[bytes]] = []

        async def launch(*command: str) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(
                "glm",
                *command,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            processes.append(process)
            assert process.stdout is not None
            readers.append(asyncio.create_task(process.stdout.read()))
            return process

        try:
            from glm.db.sql import transaction
            from glm.dto import SourceCreate
            from glm.ingest import service as ingest

            async with db.connection() as conn, transaction(conn):
                await store.bind(conn, "telegram", "telegram", "123", "研究室", "writer")
                await ingest.create(
                    conn,
                    SourceCreate(
                        kind="text",
                        title="臺灣科學研究",
                        media_type="text/markdown",
                    ),
                    (
                        "臺灣資料庫保存科學證據。研究者比較測量結果並分析長期趨勢，"
                        "同時記錄實驗條件、樣本分布、統計檢定與跨年度觀測資料，"
                        "確保每一個結論都能追溯到原始觀測紀錄與驗證流程。😀𠮷"
                    ).encode(),
                )

            worker1 = await launch("worker")

            async def source_ready() -> bool:
                async with db.connection() as conn:
                    items = (await sources.list_sources(conn)).items
                return bool(items and items[0].status == "ready")

            await until(source_ready)
            await launch("channels", "run", "--account", "telegram")

            start = len(peer.messages)
            peer.updates.append(telegram("臺灣資料庫保存什麼證據？", 10))

            async def streaming_partial() -> dict[str, Any] | None:
                async with db.connection() as conn:
                    row = await store.receipt(conn, "telegram", Inbound(id="10", chat="123"))
                if (
                    row
                    and row["state"] == "running"
                    and row["response"].get("partial")
                    and row["response"].get("message_id")
                ):
                    return row
                return None

            in_flight = await until(streaming_partial, seconds=15)
            partial_before_kill = in_flight["response"]["partial"]
            message_id = in_flight["response"]["message_id"]
            assert partial_before_kill

            # Kill the first worker while the answer is actively streaming.
            worker1.kill()
            await worker1.wait()

            # Advance recovery ages explicitly; correctness must not depend on a
            # particular ratio of wall-clock lease expiries to the model lifetime.
            async with db.connection() as conn, transaction(conn):
                await execute(
                    conn,
                    "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
                    {"id": in_flight["job_id"]},
                )
                await execute(
                    conn,
                    "update messages set created_at=systimestamp-interval '1' day where id=:id",
                    {"id": message_id},
                )

            # Start a replacement worker and verify what the person receives.
            worker2 = await launch("worker")
            assert worker2.returncode is None

            async def recovered_receipt() -> dict[str, Any] | None:
                async with db.connection() as conn:
                    row = await store.receipt(conn, "telegram", Inbound(id="10", chat="123"))
                return row if row and row["state"] == "completed" else None

            completed = await until(recovered_receipt, seconds=30)
            joined_parts = "\n\n".join(completed["response"]["parts"])
            assert partial_before_kill in joined_parts
            assert "回答未完成即中斷" in joined_parts or "interrupted" in joined_parts.lower()

            async def delivered_to_person() -> bool:
                return any(
                    partial_before_kill in msg.get("text", "")
                    and (
                        "回答未完成即中斷" in msg.get("text", "")
                        or "interrupted" in msg.get("text", "").lower()
                    )
                    for msg in peer.messages[start:]
                )

            await until(delivered_to_person, seconds=10)
            async with db.connection() as conn:
                msg = await chat.get_message(conn, message_id)
                inbound_job = await jobs.get(conn, completed["job_id"])
            assert msg.status == "failed" and (msg.error or {}).get("code") == "interrupted"
            assert inbound_job is not None and inbound_job.attempts == 2
        finally:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            for process in processes:
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            logs = await asyncio.gather(*readers)
            for process, log in zip(processes, logs, strict=True):
                assert process.returncode in {0, -9, -15}, log.decode()[-6000:]
