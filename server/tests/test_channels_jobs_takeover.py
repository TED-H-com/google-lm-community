"""Durability boundaries observed through Oracle and local platform stand-ins."""

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from channels_support import Platforms
from conftest import Sandbox
from pydantic import SecretStr
from test_channels import channel_env, paired, settle  # noqa: F401

from glm.answer.types import Message
from glm.channels.adapters import _http
from glm.channels.adapters.telegram import Telegram
from glm.channels.adapters.webhook import Webhook
from glm.channels.service import runtime
from glm.channels.settings import Account
from glm.channels.types import Attachment, Binding, DeliveryError, Inbound, Notification
from glm.db.sql import execute, rows, transaction
from glm.dto import now
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.jobs.handlers.channels import deliver, notify, reconcile, source_ready
from glm.jobs.worker import Worker
from glm.store import channels as store
from glm.store import jobs, sources

# Pytest resolves the imported fixture by its name.
# ruff: noqa: F811


async def test_capture_serializes_role_change_with_source_creation(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    receipt = await service.receive(
        "tg", Inbound(id="role-race", chat="123", text="/note role race evidence")
    )
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "capture", 60, kinds=["channel.inbound"])
    assert job

    original_create = ingest.create
    update_task: asyncio.Task[None] | None = None
    changed_before_creation = False

    async def downgrade() -> None:
        async with db.connection() as conn, transaction(conn):
            await store.patch(conn, target.id, role="reader")

    async def create_after_downgrade_attempt(conn, value, data):
        nonlocal update_task, changed_before_creation
        update_task = asyncio.create_task(downgrade())
        try:
            await asyncio.wait_for(asyncio.shield(update_task), 1)
            changed_before_creation = True
        except TimeoutError:
            pass
        return await original_create(conn, value, data)

    monkeypatch.setattr(ingest, "create", create_after_downgrade_attempt)
    try:
        await service.process(JobContext(db.registry, "test", job), receipt["id"])
        assert update_task is not None
        await asyncio.wait_for(update_task, 10)
    finally:
        if update_task is not None and not update_task.done():
            update_task.cancel()
            await asyncio.gather(update_task, return_exceptions=True)

    async with db.connection() as conn:
        assert (await store.binding(conn, target.id)).role == "reader"
        assert len((await sources.list_sources(conn)).items) == 1
    assert not changed_before_creation, "role change committed before source creation"


async def test_unbind_cancels_generation_before_preview_edit(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    started, release = asyncio.Event(), asyncio.Event()

    async def events(prepared):
        started.set()
        await release.wait()
        yield SimpleNamespace(name="delta", data={"text": "revoked answer"})
        await asyncio.sleep(0.25)
        yield SimpleNamespace(
            name="message.completed",
            data={
                "message": Message(
                    id="01M80000000000000000000112",
                    thread_id=prepared.thread_id,
                    role="assistant",
                    content="revoked answer",
                    status="completed",
                    evidence="grounded",
                    created_at=now(),
                ).model_dump(mode="json")
            },
        )

    monkeypatch.setattr(service.answers, "events", events)
    receipt = await service.receive("tg", Inbound(id="revoke-preview", chat="123", text="question"))
    queued = await service.receive(
        "tg", Inbound(id="queued-capture", chat="123", text="/note queued capture")
    )
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "preview", 60, kinds=["channel.inbound"])
    assert job
    assert job.payload["inbox_id"] == receipt["id"]
    task = asyncio.create_task(service.process(JobContext(db.registry, "test", job), receipt["id"]))
    try:
        await asyncio.wait_for(started.wait(), 10)
        async with db.connection() as conn, transaction(conn):
            await store.unbind(conn, target.id)
        async with db.connection() as conn:
            saved_job = await jobs.get(conn, job.id)
            queued_job = await jobs.get(conn, queued["job_id"])
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not any("revoked answer" in message.get("text", "") for message in channel_env.messages)
    assert saved_job is not None and saved_job.state == "cancelled"
    assert queued_job is not None and queued_job.state == "queued"


@pytest.mark.parametrize("revoke_at", ["send", "edit"])
async def test_preview_checks_binding_before_platform_call(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, revoke_at: str
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    original_prepare = service.answers.prepare

    async def revoke() -> None:
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set revoked_at=systimestamp where id=:id",
                {"id": target.id},
            )

    async def prepare(*args, **kwargs):
        result = await original_prepare(*args, **kwargs)
        if revoke_at == "send":
            await revoke()
        return result

    async def events(prepared):
        if revoke_at == "edit":
            await revoke()
        yield SimpleNamespace(name="delta", data={"text": "private preview"})
        await asyncio.sleep(0.25)

    monkeypatch.setattr(service.answers, "prepare", prepare)
    monkeypatch.setattr(service.answers, "events", events)
    receipt = await service.receive("tg", Inbound(id="check-preview", chat="123", text="question"))
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "preview", 60, kinds=["channel.inbound"])
    assert job
    await service.process(JobContext(db.registry, "test", job), receipt["id"])
    if revoke_at == "send":
        assert not channel_env.messages, "preview was sent after revocation"
    else:
        assert channel_env.messages
        assert not any(m["method"] == "editMessageText" for m in channel_env.messages)


@pytest.mark.parametrize("operation", ["send", "edit", "fallback"])
async def test_delivery_rechecks_binding_before_each_platform_call(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    event = Inbound(id="delivery-revoke", chat="123")
    context = {"event": event.model_dump()}
    async with db.connection() as conn, transaction(conn):
        previous = await store.queue_delivery(conn, target, "previous", "old", "answer", context)
        await store.delivery_result(conn, previous, remote_id="old-message")
        previous_job = await jobs.claim(conn, "previous", 60, kinds=["channel.deliver"])
        assert previous_job
        await jobs.complete(conn, previous_job)
        current_context = {**context, "after_delivery": previous}
        if operation != "send":
            current_context["edit_id"] = "preview-message"
        identity = await store.queue_delivery(
            conn, target, "delivery-revoke", "private answer", "answer", current_context
        )
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    assert job

    if operation == "fallback":

        async def failed_edit(*args, **kwargs):
            assert (await db.registry.pool("test")).busy == 0
            async with db.connection() as conn, transaction(conn):
                await store.unbind(conn, target.id)
            raise DeliveryError("edit_rejected", permanent=True)

        monkeypatch.setattr(service.adapter("tg"), "edit", failed_edit)
    else:
        original_delivery = store.delivery

        async def revoke_during_predecessor_read(conn, delivery_id):
            item = await original_delivery(conn, delivery_id)
            if delivery_id == previous:
                async with db.connection() as other, transaction(other):
                    await store.unbind(other, target.id)
            return item

        monkeypatch.setattr(store, "delivery", revoke_during_predecessor_read)

    result = await deliver(JobContext(db.registry, "test", job), job.payload)
    assert not channel_env.messages, f"{operation} sent after the binding was revoked"
    assert result["state"] == "skipped"
    async with db.connection() as conn:
        assert (await store.delivery(conn, identity))["state"] == "failed"


async def revoke_and_rebind(db: Sandbox, target: Binding) -> None:
    async with db.connection() as conn, transaction(conn):
        await store.unbind(conn, target.id)
    async with db.connection() as conn, transaction(conn):
        rebound = await store.bind(
            conn,
            target.account,
            target.channel,
            target.chat_id,
            role=target.role,
            language=target.language,
        )
    assert rebound.id == target.id


@pytest.mark.parametrize("started", [False, True])
async def test_rebind_does_not_revive_targeted_notification(
    db: Sandbox, channel_env: Platforms, started: bool
) -> None:
    target = await paired(db)
    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(
            conn,
            "channel.notify",
            {"target": target.id, "kind": "job", "title": "old private notice"},
        )
        broadcast = await jobs.enqueue(
            conn,
            "channel.notify",
            {"target": "all", "kind": "job", "title": "broadcast"},
            run_after=now() + timedelta(days=1),
        )
        job = await jobs.claim(conn, "notify", 60, kinds=["channel.notify"]) if started else None
    await revoke_and_rebind(db, target)
    if job is None:
        async with db.connection() as conn, transaction(conn):
            job = await jobs.claim(conn, "notify", 60, kinds=["channel.notify"])
    if job:
        await notify(JobContext(db.registry, "test", job), job.payload)
    async with db.connection() as conn, transaction(conn):
        delivery_job = await jobs.claim(conn, "deliver", 60, kinds=["channel.deliver"])
    if delivery_job:
        await deliver(JobContext(db.registry, "test", delivery_job), delivery_job.payload)
    assert not channel_env.messages, "old notification was sent after rebinding"
    async with db.connection() as conn:
        saved, saved_broadcast = await jobs.get(conn, queued.id), await jobs.get(conn, broadcast.id)
        assert saved and saved.state == "cancelled"
        assert saved_broadcast and saved_broadcast.state == "queued"


@pytest.mark.parametrize("started", [False, True])
async def test_rebind_cancels_source_ready_before_it_enqueues_notification(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    target = await paired(db)
    async with db.connection() as conn, transaction(conn):
        receipt = await store.accept(
            conn, target, Inbound(id="old-upload", chat="123"), {"parts": []}
        )
        queued = await jobs.enqueue(
            conn,
            "channel.source_ready",
            {"binding_id": target.id, "source_ids": ["missing-source"], "inbox_id": receipt["id"]},
        )
        job = (
            await jobs.claim(conn, "source-ready", 60, kinds=["channel.source_ready"])
            if started
            else None
        )

    if started:
        original_inbox = store.inbox

        async def rebind_after_read(conn, identity):
            result = await original_inbox(conn, identity)
            await revoke_and_rebind(db, target)
            return result

        monkeypatch.setattr(store, "inbox", rebind_after_read)
        assert job
        await source_ready(JobContext(db.registry, "test", job), job.payload)
    else:
        await revoke_and_rebind(db, target)
    async with db.connection() as conn:
        notification_jobs = await rows(conn, "select id from jobs where kind='channel.notify'")
        saved = await jobs.get(conn, queued.id)
    assert not notification_jobs, "old source watcher queued a notification after rebinding"
    assert saved and saved.state == "cancelled"
    assert not channel_env.messages


@pytest.mark.parametrize("revoke_at", ["before_worker", "before_send"])
async def test_rebinding_does_not_revive_pending_delivery(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, revoke_at: str
) -> None:
    target = await paired(db)
    event = Inbound(id="old-delivery", chat="123")
    async with db.connection() as conn, transaction(conn):
        previous = await store.queue_delivery(
            conn, target, "old-predecessor", "old", "answer", {"event": event.model_dump()}
        )
        await store.delivery_result(conn, previous, remote_id="old-message")
        previous_job = await jobs.claim(conn, "previous", 60, kinds=["channel.deliver"])
        assert previous_job
        await jobs.complete(conn, previous_job)
        identity = await store.queue_delivery(
            conn,
            target,
            "old-delivery",
            "old private reply",
            "answer",
            {"event": event.model_dump(), "after_delivery": previous},
        )
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    assert job

    if revoke_at == "before_worker":
        await revoke_and_rebind(db, target)
    else:
        original_delivery = store.delivery

        async def rebind_during_predecessor_read(conn, delivery_id):
            item = await original_delivery(conn, delivery_id)
            if delivery_id == previous:
                await revoke_and_rebind(db, target)
            return item

        monkeypatch.setattr(store, "delivery", rebind_during_predecessor_read)

    await deliver(JobContext(db.registry, "test", job), job.payload)
    assert not channel_env.messages, "old pending delivery was sent after rebinding"
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
        saved_job = await jobs.get(conn, job.id)
    assert saved["state"] == "failed" and saved["last_error"] == "binding_revoked"
    assert saved_job is not None and saved_job.state == "cancelled"


@pytest.mark.parametrize("permanent", [False, True])
async def test_rebinding_does_not_revive_inflight_delivery_failure(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, permanent: bool
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    event = Inbound(id="inflight-failure", chat="123")
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn, target, "inflight-failure", "reply", "answer", {"event": event.model_dump()}
        )
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    assert job

    async def fail_after_rebinding(*args, **kwargs):
        await revoke_and_rebind(db, target)
        raise DeliveryError("platform_http_403" if permanent else "temporary", permanent=permanent)

    monkeypatch.setattr(service.adapter("tg"), "send", fail_after_rebinding)
    if permanent:
        await deliver(JobContext(db.registry, "test", job), job.payload)
    else:
        with pytest.raises(jobs.LeaseLost):
            await deliver(JobContext(db.registry, "test", job), job.payload)
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
        saved_job = await jobs.get(conn, job.id)
        rebound = await store.binding(conn, target.id)
    assert saved["state"] == "failed" and saved["last_error"] == "binding_revoked"
    assert saved_job is not None and saved_job.state == "cancelled"
    assert rebound.deliverable


async def test_delivery_cannot_be_queued_after_unbind(db: Sandbox, channel_env: Platforms) -> None:
    target = await paired(db)
    event = Inbound(id="late-queue", chat="123")
    async with db.connection() as conn, transaction(conn):
        await store.unbind(conn, target.id)
    async with db.connection() as conn, transaction(conn):
        with pytest.raises(store.BindingUnavailable):
            await store.queue_delivery(
                conn, target, "late-queue", "reply", "answer", {"event": event.model_dump()}
            )


async def test_rebind_cancels_delivery_from_preexisting_revocation(
    db: Sandbox, channel_env: Platforms
) -> None:
    target = await paired(db)
    event = Inbound(id="legacy-delivery", chat="123")
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn,
            target,
            "legacy-delivery",
            "old private reply",
            "answer",
            {"event": event.model_dump()},
        )
        # A binding revoked by an older version still has pending delivery rows.
        await execute(
            conn,
            "update channel_bindings set revoked_at=systimestamp where id=:id",
            {"id": target.id},
        )
    async with db.connection() as conn, transaction(conn):
        rebound = await store.bind(
            conn,
            target.account,
            target.channel,
            target.chat_id,
            role=target.role,
            language=target.language,
        )
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    assert rebound.id == target.id
    if job:
        await deliver(JobContext(db.registry, "test", job), job.payload)
    assert not channel_env.messages, "a preexisting revoked delivery was sent after rebinding"
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
    assert saved["state"] == "failed" and saved["last_error"] == "binding_revoked"


async def test_inflight_success_is_recorded_after_unbind(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    event = Inbound(id="inflight-success", chat="123")
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn, target, "inflight-success", "reply", "answer", {"event": event.model_dump()}
        )
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    assert job
    original_send = service.adapter("tg").send

    async def sent_before_rebinding(*args, **kwargs):
        remote = await original_send(*args, **kwargs)
        await revoke_and_rebind(db, target)
        return remote

    monkeypatch.setattr(service.adapter("tg"), "send", sent_before_rebinding)
    result = await deliver(JobContext(db.registry, "test", job), job.payload)
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
        saved_job = await jobs.get(conn, job.id)
    assert result["state"] == "sent" and saved["state"] == "sent"
    assert saved_job is not None and saved_job.state == "cancelled"
    assert len(channel_env.messages) == 1


async def test_reconcile_does_not_revive_cancelled_inbox_after_rebinding(
    db: Sandbox, channel_env: Platforms
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    receipt = await service.receive("tg", Inbound(id="abandoned", chat="123", text="question"))
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, receipt["job_id"])
    await revoke_and_rebind(db, target)
    async with db.connection() as conn, transaction(conn):
        await store.reconcile_inbox(conn, {"en": "old error", "zh-Hant": "舊錯誤"})
        job = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
    if job:
        await deliver(JobContext(db.registry, "test", job), job.payload)
    assert not channel_env.messages, "reconciliation revived an old reply after rebinding"
    async with db.connection() as conn:
        saved = await store.inbox(conn, receipt["id"])
    assert saved["state"] == "completed" and saved["response"].get("cancelled") is True


async def test_reconcile_and_unbind_do_not_deadlock(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    receipt = await service.receive("tg", Inbound(id="reconcile-race", chat="123", text="question"))
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, receipt["job_id"])
        await store.patch(conn, target.id, active_job=receipt["job_id"])

    paused, proceed, unbind_locked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_many, original_cancel = store.executemany, jobs.cancel

    async def pause_reconcile(conn, sql, values, types=None):
        if "insert into channel_deliveries" in sql:
            paused.set()
            await proceed.wait()
        return await original_many(conn, sql, values, types)

    async def observe_cancel(conn, job_id):
        result = await original_cancel(conn, job_id)
        if job_id == receipt["job_id"]:
            unbind_locked.set()
        return result

    async def reconcile_now():
        async with db.connection() as conn, transaction(conn):
            await store.reconcile_inbox(conn, {"en": "old error", "zh-Hant": "舊錯誤"})

    async def unbind_now():
        async with db.connection() as conn, transaction(conn):
            await store.unbind(conn, target.id)

    monkeypatch.setattr(store, "executemany", pause_reconcile)
    monkeypatch.setattr(jobs, "cancel", observe_cancel)
    reconciling = asyncio.create_task(reconcile_now())
    unbinding: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(paused.wait(), 10)
        unbinding = asyncio.create_task(unbind_now())
        try:
            await asyncio.wait_for(unbind_locked.wait(), 3)
        except TimeoutError:
            pass
        proceed.set()
        await asyncio.wait_for(asyncio.gather(reconciling, unbinding), 10)
    finally:
        proceed.set()
        tasks = [task for task in (reconciling, unbinding) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_preview_cannot_overwrite_final_and_no_session_spans_edit(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    await paired(db)
    service = runtime(db.registry)
    adapter = service.adapter("tg")
    started, release = asyncio.Event(), asyncio.Event()
    original_edit = adapter.edit

    async def slow_edit(event, message_id, text, **kwargs):
        assert (await db.registry.pool("test")).busy == 0
        if text == "partial":
            started.set()
            await release.wait()
        await original_edit(event, message_id, text, **kwargs)

    async def events(prepared):
        yield SimpleNamespace(name="delta", data={"text": "partial"})
        await started.wait()
        yield SimpleNamespace(
            name="message.completed",
            data={
                "message": Message(
                    id="01M80000000000000000000111",
                    thread_id=prepared.thread_id,
                    role="assistant",
                    content="final answer",
                    status="completed",
                    evidence="grounded",
                    created_at=now(),
                ).model_dump(mode="json")
            },
        )

    monkeypatch.setattr(adapter, "edit", slow_edit)
    monkeypatch.setattr(service.answers, "events", events)
    receipt = await service.receive("tg", Inbound(id="preview-race", chat="123", text="question"))
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "preview", 60, kinds=["channel.inbound"])
    assert job
    try:
        await asyncio.wait_for(
            service.process(JobContext(db.registry, "test", job), receipt["id"]), 10
        )
        async with db.connection() as conn, transaction(conn):
            await jobs.complete(conn, job)
            sending = await jobs.claim(conn, "delivery", 60, kinds=["channel.deliver"])
        assert sending
        await deliver(JobContext(db.registry, "test", sending), sending.payload)
        release.set()
        await service.close()
        assert channel_env.messages[-1]["text"] == "final answer", (
            "stale preview overwrote final answer"
        )
    finally:
        release.set()
        await service.close()


async def test_delivery_success_survives_lost_lease(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    event = Inbound(id="sent-once", chat="123")
    async with db.connection() as conn, transaction(conn):
        identity = await store.queue_delivery(
            conn, target, "success-race", "answer", "reply", {"event": event.model_dump()}
        )
        job = await jobs.claim(conn, "sender", 60, kinds=["channel.deliver"])
    assert job
    original_send = service.adapter("tg").send

    async def send_then_lose(event, text, **kwargs):
        remote = await original_send(event, text, **kwargs)
        async with db.connection() as conn, transaction(conn):
            await jobs.cancel(conn, job.id)
        return remote

    monkeypatch.setattr(service.adapter("tg"), "send", send_then_lose)
    try:
        await deliver(JobContext(db.registry, "test", job), job.payload)
    except jobs.LeaseLost:
        pass
    async with db.connection() as conn:
        saved = await store.delivery(conn, identity)
    assert saved["state"] == "sent", "known platform success must commit after lease loss"
    assert saved["remote_id"]


@pytest.mark.parametrize("failure_at", ["event", "finalize", "acquire"])
async def test_full_process_failure_boundary(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, failure_at: str
) -> None:
    await paired(db)
    service = runtime(db.registry)
    receipt = await service.receive("tg", Inbound(id="malformed", chat="123", text="/help"))
    async with db.connection() as conn, transaction(conn):
        if failure_at == "event":
            await execute(
                conn,
                "update channel_inbox set event=:event where id=:id",
                {"id": receipt["id"], "event": {"attachments": "invalid"}},
            )
        job = await jobs.claim(conn, "failure", 60, kinds=["channel.inbound"])
    assert job
    original = service.queue_text if failure_at == "finalize" else store.acquire_chat
    called = False

    async def once(*args, **kwargs):
        nonlocal called
        if not called:
            called = True
            raise ValueError("injected boundary failure")
        return await original(*args, **kwargs)

    if failure_at == "finalize":
        monkeypatch.setattr(service, "queue_text", once)
    elif failure_at == "acquire":
        monkeypatch.setattr(store, "acquire_chat", once)
    await service.process(JobContext(db.registry, "test", job), receipt["id"])
    async with db.connection() as conn:
        saved = await store.inbox(conn, receipt["id"])
        deliveries = await rows(conn, "select id from channel_deliveries where state='pending'")
    assert saved["state"] == "completed"
    assert "could not be completed" in saved["response"]["parts"][0]
    assert len(deliveries) == 1


async def test_live_predecessor_retry_after_is_not_declared_abandoned(
    db: Sandbox, channel_env: Platforms
) -> None:
    target = await paired(db)
    event = Inbound(id="parts", chat="123")
    async with db.connection() as conn, transaction(conn):
        prior = await store.queue_delivery(
            conn, target, "part:0", "first", "reply", {"event": event.model_dump()}
        )
        later = await store.queue_delivery(
            conn,
            target,
            "part:1",
            "second",
            "reply",
            {"event": event.model_dump(), "after_delivery": prior},
        )
        await execute(
            conn,
            "update jobs set run_after=systimestamp+interval '5' minute where dedupe_key=:key",
            {"key": f"channel.deliver:{prior}"},
        )
        await execute(
            conn,
            "update jobs set created_at=systimestamp-interval '2' minute where dedupe_key=:key",
            {"key": f"channel.deliver:{later}"},
        )
        job = await jobs.claim(conn, "ordered", 60, kinds=["channel.deliver"])
    assert job
    with pytest.raises(jobs.LeaseLost):
        await deliver(JobContext(db.registry, "test", job), job.payload)
    async with db.connection() as conn:
        assert (await store.delivery(conn, prior))["state"] == "pending"
        assert (await store.delivery(conn, later))["state"] == "pending"
    assert not channel_env.messages


async def test_webhook_path_redacted_without_record_factory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_path = "unguessable_path_credential"
    url = f"https://hooks.example/services/team/{secret_path}"
    webhook = Webhook(
        Account(channel="webhook", secret=SecretStr("configured-hmac-123"), outbound_url=url)
    )
    old_factory = logging.getLogRecordFactory()
    logging.setLogRecordFactory(logging.LogRecord)
    try:
        with caplog.at_level(logging.INFO):
            try:
                raise RuntimeError(url)
            except RuntimeError:
                logging.getLogger("takeover.url").exception("request %s", url)
        assert secret_path not in caplog.text
        assert secret_path not in str(await webhook.check())
        assert "bottom" in _http.redact("https://example.test/bottom/page")
    finally:
        logging.setLogRecordFactory(old_factory)


async def test_unknown_notice_kind_and_literal_digest_title(
    db: Sandbox, channel_env: Platforms
) -> None:
    await paired(db)
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(
            conn,
            "channel.notify",
            Notification(
                kind="digest",
                title="[literal](https://example.test)",
                body_markdown="learning digest",
            ).model_dump(),
        )
        await jobs.enqueue(
            conn,
            "channel.notify",
            Notification(
                kind="future_notice", title="notice", body_markdown="ordinary notice"
            ).model_dump(),
        )
    await settle(db)
    await service.receive("tg", Inbound(id="digest-read", chat="123", text="/digest"))
    await settle(db)
    final = channel_env.messages[-1]
    assert "learning digest" in final["text"] and "ordinary notice" not in final["text"]
    assert "[literal](https://example.test)" in final["text"]
    assert not any(entity["type"] == "text_link" for entity in final["entities"])


async def test_abandoned_inbox_is_completed_in_bounded_batches(
    db: Sandbox, channel_env: Platforms
) -> None:
    await paired(db)
    service = runtime(db.registry)
    records = [
        await service.receive("tg", Inbound(id=f"abandoned-{i}", chat="123", text="question"))
        for i in range(3)
    ]
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update jobs set state='failed' where kind='channel.inbound'")
        assert (
            await store.reconcile_inbox(conn, {"en": "failure", "zh-Hant": "處理失敗"}, limit=2)
            == 2
        )
    async with db.connection() as conn, transaction(conn):
        assert await store.reconcile_inbox(conn, {"en": "failure", "zh-Hant": "處理失敗"}) == 1
        assert await store.reconcile_inbox(conn, {"en": "failure", "zh-Hant": "處理失敗"}) == 0
    async with db.connection() as conn:
        for record in records:
            assert (await store.inbox(conn, record["id"]))["state"] == "completed"
        assert len(await rows(conn, "select id from channel_deliveries")) == 3


async def test_stop_persists_validated_partial_citations(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import aclosing

    from glm.store import chat

    target = await paired(db)
    service = runtime(db.registry)
    await service.receive(
        "tg",
        Inbound(id="cited-source", chat="123", text="/note 臺灣😀𠮷的實驗記錄：溫度為92 Kelvin。"),
    )
    await settle(db)
    seen = asyncio.Event()
    original = service.answers.events

    async def paused(prepared):
        text = ""
        async with aclosing(original(prepared)) as stream:
            async for event in stream:
                yield event
                if event.name == "delta":
                    text += event.data["text"]
                    if "[1]" in text:
                        seen.set()
                        await asyncio.Event().wait()

    monkeypatch.setattr(service.answers, "events", paused)
    receipt = await service.receive(
        "tg", Inbound(id="cited-question", chat="123", text="臺灣實驗溫度為多少？")
    )
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "cited", 60, kinds=["channel.inbound"])
    assert job
    task = asyncio.create_task(service.process(JobContext(db.registry, "test", job), receipt["id"]))
    try:
        await asyncio.wait_for(seen.wait(), 20)
        await service.receive("tg", Inbound(id="cited-stop", chat="123", text="/stop"))
        with pytest.raises(jobs.LeaseLost):
            await task
        async with db.connection() as conn:
            binding = await store.binding(conn, target.id)
            assert binding.thread_id is not None
            messages = await chat.list_messages(conn, thread_id=binding.thread_id)
            assistant = next(m for m in messages.items if m.role == "assistant")
            assert assistant.status == "cancelled" and assistant.citations
            for citation in assistant.citations:
                version = await rows(
                    conn,
                    "select text_content from source_versions where source_id=:id and version=:v",
                    {"id": citation.source_id, "v": citation.version},
                )
                assert (
                    version[0]["text_content"][citation.char_start : citation.char_end]
                    == citation.quote
                )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_malformed_poll_update_is_audited_before_offset_advance(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.runner import poll

    service = runtime(db.registry)
    adapter = service.adapter("tg")
    stop = asyncio.Event()
    assert isinstance(adapter, Telegram)
    original = adapter.call
    calls = 0
    observed = []

    async def call(method, data=None, **kwargs):
        nonlocal calls
        if method == "getUpdates":
            calls += 1
            if calls == 1:
                return [{"update_id": 1, "message": {"message_id": 1, "text": "hello", "chat": {}}}]
            async with db.connection() as conn:
                records = await rows(
                    conn, "select detail from audit_log where action='channel.update_skipped'"
                )
            stop.set()
            assert data is not None
            observed.append((records, data["offset"]))
            return []
        return await original(method, data, **kwargs)

    monkeypatch.setattr(adapter, "call", call)
    await asyncio.wait_for(poll(service, "tg", adapter, stop), 15)
    assert calls == 2
    assert observed[0][0] and observed[0][0][0]["detail"]["update_id"] == 1
    assert observed[0][1] == 2


async def test_credentials_precede_notebook_access(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from glm.api.app import create_app

    db.registry.settings.owner_token = SecretStr("owner-test")
    db.registry.settings.auth_disabled = False
    original = db.registry.probe
    probes = []

    async def probe(slug, **kwargs):
        probes.append(slug)
        return await original(slug, **kwargs)

    monkeypatch.setattr(db.registry, "probe", probe)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://local"
    ) as client:
        for slug in ("test", "unknown"):
            for token in (None, "invalid"):
                response = await client.get(
                    f"/api/v1/notebooks/{slug}/channels",
                    headers={"Authorization": f"Bearer {token}"} if token else {},
                )
                assert response.status_code == 401
        for channel, account, headers in (
            ("telegram", "tg", {"X-Telegram-Bot-Api-Secret-Token": "wrong"}),
            ("line", "line", {"X-Line-Signature": "wrong"}),
            ("webhook", "hook", {"X-GLM-Timestamp": "0", "X-GLM-Signature": "wrong"}),
        ):
            response = await client.post(
                f"/channels/{channel}/{account}", content=b"not even JSON", headers=headers
            )
            assert response.status_code == 401
    assert probes == []


async def test_captured_caption_stays_with_original_notebook_after_deselect(
    db: Sandbox, channel_env: Platforms
) -> None:
    target = await paired(db)
    service = runtime(db.registry)
    receipt = await service.receive(
        "tg",
        Inbound(
            id="capture-switch",
            chat="123",
            text="What is in the document?",
            attachments=[Attachment(id="pdf", filename="paper.pdf", media_type="application/pdf")],
        ),
    )
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "capture", 60, kinds=["channel.inbound"])
    assert job
    await service.process(JobContext(db.registry, "test", job), receipt["id"])
    async with db.connection() as conn, transaction(conn):
        await jobs.complete(conn, job)
        await execute(
            conn,
            "update channel_bindings set deselected_at=systimestamp where id=:id",
            {"id": target.id},
        )
    worker = Worker(db.registry)
    worker.handlers = {"source.ingest": worker.handlers["source.ingest"]}
    await worker.tick()
    active = [task for tasks in worker.tasks.values() for task in tasks]
    if active:
        await asyncio.gather(*active)
    async with db.connection() as conn, transaction(conn):
        watcher = await jobs.claim(conn, "watch", 60, kinds=["channel.source_ready"])
    assert watcher
    await source_ready(JobContext(db.registry, "test", watcher), watcher.payload)
    async with db.connection() as conn:
        captions = await rows(
            conn,
            "select * from channel_inbox where event_id=:id",
            {"id": f"caption:{receipt['id']}"},
        )
        assert len(captions) == 1 and captions[0]["binding_id"] == target.id
        assert (await store.inbox(conn, receipt["id"]))["response"]["source_notified"]


async def test_reconciliation_closes_terminal_delivery_but_preserves_live_job(
    db: Sandbox, channel_env: Platforms
) -> None:
    target = await paired(db)
    event = Inbound(id="recover-delivery", chat="123")
    async with db.connection() as conn, transaction(conn):
        failed, live = [
            await store.queue_delivery(
                conn, target, f"terminal:{i}", "reply", "reply", {"event": event.model_dump()}
            )
            for i in range(2)
        ]
        await execute(
            conn,
            "update jobs set state='failed' where dedupe_key=:key",
            {"key": f"channel.deliver:{failed}"},
        )
        await jobs.enqueue(conn, "channel.reconcile", {})
        job = await jobs.claim(conn, "recover", 60, kinds=["channel.reconcile"])
    assert job
    await reconcile(JobContext(db.registry, "test", job), job.payload)
    async with db.connection() as conn:
        assert (await store.delivery(conn, failed))["state"] == "failed"
        assert (await store.delivery(conn, live))["state"] == "pending"
