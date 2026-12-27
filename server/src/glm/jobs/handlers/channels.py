"""Durable channel ingress, notification fanout, delivery retries and source completion."""

from contextlib import suppress
from datetime import datetime
from typing import Any

from pydantic import Field, ValidationError

from glm.channels import render
from glm.channels.service import runtime
from glm.channels.text import say
from glm.channels.types import DeliveryError, Inbound, Notification
from glm.db.sql import Connection, transaction
from glm.dto import DTO, JsonObject, now
from glm.jobs.context import JobContext
from glm.jobs.errors import record_failure
from glm.jobs.registry import job_handler
from glm.store import channels as store
from glm.store import jobs


async def retry(ctx: JobContext, error: str, seconds: float, *, spend_attempt: bool = True) -> None:
    async with ctx.connection() as conn, transaction(conn):
        if spend_attempt:
            await jobs.fail(conn, ctx.job, error, backoff_seconds=seconds)
        else:
            await jobs.release(conn, ctx.job)
            await jobs.defer(conn, ctx.job.id, seconds, error)
    raise jobs.LeaseLost(ctx.job.id)


@job_handler("channel.inbound")
async def inbound(ctx: JobContext, payload: JsonObject) -> JsonObject:
    return await runtime(ctx.registry).process(ctx, payload["inbox_id"])


@job_handler("channel.reconcile")
async def reconcile(ctx: JobContext, payload: JsonObject) -> JsonObject:
    service = runtime(ctx.registry)
    async with ctx.connection() as conn, transaction(conn):
        completed = await store.reconcile_inbox(
            conn, {language: say("error", language) for language in ("en", "zh-Hant")}
        )
        failed_deliveries = await store.reconcile_deliveries(conn)
    async with ctx.connection() as conn, transaction(conn):
        pruned = await store.prune(conn, retention_days=service.settings.channel_retention_days)
    return {"completed": completed, "failed_deliveries": failed_deliveries, **pruned}


@job_handler("channel.deselect")
async def deselect(ctx: JobContext, payload: JsonObject) -> JsonObject:
    service = runtime(ctx.registry)
    account = str(payload["account"])
    chat_id = str(payload["chat_id"])
    selected_at = datetime.fromisoformat(str(payload["selected_at"]))
    unreachable = await service.deselect_others(
        ctx.slug, account, chat_id, selected_at, str(payload["binding_id"])
    )
    if unreachable:
        delay = min(60.0, float(2 ** min(ctx.job.attempts, 6)))
        await retry(ctx, "deselect_peer_unreachable", delay, spend_attempt=False)
    return {"deselected": True}


@job_handler("channel.notify")
async def notify(ctx: JobContext, payload: JsonObject) -> JsonObject:
    try:
        value = Notification.model_validate(payload)
    except ValidationError as exc:
        fields = ", ".join(
            ".".join(str(part) for part in err.get("loc", ())) or "payload" for err in exc.errors()
        )
        msg = f"Invalid channel.notify payload field(s): {fields}"
        async with ctx.connection() as conn, transaction(conn):
            terminal_job = ctx.job.model_copy(update={"max_attempts": ctx.job.attempts})
            await jobs.fail(conn, terminal_job, msg)
        raise jobs.LeaseLost(ctx.job.id) from None
    service = runtime(ctx.registry)
    async with ctx.connection() as conn, transaction(conn):
        await store.notification(conn, ctx.job.id, value.model_dump())
        targets = await store.bindings(conn)
        selected = [
            target
            for target in targets
            if (target.deliverable or (value.kind == "test" and target.id == value.target))
            and (value.target == "all" or target.id == value.target)
        ]
        text = render.notice(value.model_dump())
        queued = 0
        for target in selected:
            try:
                await store.lock_binding(conn, target.id, selected=False)
            except store.BindingUnavailable:
                continue
            if await ctx.cancelled(conn):
                return {"cancelled": True}
            event = Inbound(id=ctx.job.id, chat=target.chat_id, language=target.language)
            await service.queue_text(
                conn, target, event, f"notify:{ctx.job.id}:{target.id}", text, kind=value.kind
            )
            queued += 1
    return {"queued_bindings": queued}


class _DeliveryContext(DTO):
    event: Inbound
    suggestions: list[str] = Field(default_factory=list)
    after_delivery: str | None = None
    edit_id: str | None = None
    discord_references: str | None = None


@job_handler("channel.deliver")
async def deliver(ctx: JobContext, payload: JsonObject) -> JsonObject:
    service = runtime(ctx.registry)
    previous_active = False
    async with ctx.connection() as conn:
        item = await store.delivery(conn, payload["delivery_id"])
        if item["state"] in {"sent", "failed"}:
            return {"state": item["state"]}
        try:
            context = _DeliveryContext.model_validate(item["context"])
            previous = (
                await store.delivery(conn, context.after_delivery)
                if context.after_delivery
                else None
            )
        except (ValidationError, KeyError):
            # Retrying cannot repair a malformed context or a missing predecessor.
            # Don't log the validation error, which can contain private message text.
            async with transaction(conn):
                await store.delivery_result(
                    conn, item["id"], error="invalid_delivery_context", permanent=True
                )
            return {"state": "failed", "error": "invalid_delivery_context"}
        target = await store.binding(conn, item["binding_id"])
        if previous and previous["state"] == "pending":
            previous_active = await store.delivery_job_active(conn, previous["id"])
    if previous and previous["state"] == "pending":
        if previous_active:
            await retry(ctx, "delivery_order", 1, spend_attempt=False)
        async with ctx.connection() as conn, transaction(conn):
            await store.delivery_result(
                conn, previous["id"], error="predecessor_abandoned", permanent=True
            )
    if item["retry_at"] and item["retry_at"] > now():
        await retry(
            ctx,
            "platform_retry_after",
            (item["retry_at"] - now()).total_seconds(),
            spend_attempt=False,
        )
    if (not target.deliverable and item["kind"] != "test") or target.revoked_at:
        async with ctx.connection() as conn, transaction(conn):
            await store.delivery_result(
                conn, item["id"], error="binding_unavailable", permanent=True
            )
        return {"state": "skipped"}
    adapter = service.adapter(target.account)
    event = context.event
    suggestions = context.suggestions
    text = item["body"]
    if context.discord_references is not None:
        text = render.AnswerText(text, context.discord_references)

    async def binding_available() -> bool:
        if await service.binding_live(ctx.slug, target.id, delivery_id=item["id"]):
            return True
        async with ctx.connection() as conn, transaction(conn):
            await store.delivery_result(
                conn, item["id"], error="binding_unavailable", permanent=True
            )
        return False

    async def set_deliverable(conn: Connection, value: bool) -> None:
        try:
            await store.lock_binding(conn, target.id, selected=False)
        except store.BindingUnavailable:
            return
        if (await store.delivery(conn, item["id"]))["state"] == "pending":
            await store.patch(conn, target.id, deliverable=value)

    try:
        if message_id := context.edit_id:
            try:
                if not await binding_available():
                    return {"state": "skipped"}
                await adapter.edit(
                    event,
                    message_id,
                    text,
                    suggestions=suggestions,
                    key=item["delivery_key"],
                )
            except DeliveryError as exc:
                if not exc.permanent:
                    raise
                if not await binding_available():
                    return {"state": "skipped"}
                message_id = await adapter.send(
                    event,
                    text,
                    suggestions=suggestions,
                    key=item["delivery_key"],
                )
        else:
            if not await binding_available():
                return {"state": "skipped"}
            message_id = await adapter.send(
                event,
                text,
                suggestions=suggestions,
                key=item["delivery_key"],
            )
    except DeliveryError as exc:
        detail = record_failure(exc)
        delay = max(exc.retry_after, min(3600, 2**ctx.job.attempts))
        terminal = exc.permanent or ctx.job.attempts >= ctx.job.max_attempts
        async with ctx.connection() as conn, transaction(conn):
            if detail in {"platform_http_403", "platform_http_410"}:
                await set_deliverable(conn, False)
            await store.delivery_result(
                conn, item["id"], error=detail, permanent=terminal, retry_after=delay
            )
        if not terminal:
            await retry(ctx, detail, delay)
        return {"state": "failed", "error": detail}
    async with ctx.connection() as conn, transaction(conn):
        # Platform success is a fact even when our lease expired during the send.
        # Never roll that receipt back because a heartbeat/cancellation lost its race.
        if not target.deliverable:
            await set_deliverable(conn, True)
        await store.delivery_result(conn, item["id"], remote_id=message_id)
    with suppress(Exception):
        async with ctx.connection() as conn, transaction(conn):
            await store.prune(conn, retention_days=service.settings.channel_retention_days)
    return {"state": "sent"}


@job_handler("channel.source_ready")
async def source_ready(ctx: JobContext, payload: JsonObject) -> JsonObject:
    service = runtime(ctx.registry)
    async with ctx.connection() as conn:
        target = await store.binding(conn, payload["binding_id"])
        records = await store.source_states(conn, payload["source_ids"])
        original = await store.inbox(conn, payload["inbox_id"])
    if target.revoked_at or original["response"].get("source_notified"):
        return {"revoked_or_already_notified": True}

    by_id = {row["id"]: row for row in records}
    missing_ids = [sid for sid in payload["source_ids"] if sid not in by_id]

    def _is_still_processing(row: dict[str, Any]) -> bool:
        if row["status"] == "ready":
            return False
        if row["status"] == "failed":
            return row.get("job_state") in {"queued", "running"}
        return row.get("job_state") in {"queued", "running"}

    still_processing = [row for row in records if _is_still_processing(row)]
    age = (now() - ctx.job.created_at).total_seconds()
    timed_out = (
        age >= service.settings.channel_source_ready_max_age
        or ctx.job.attempts >= ctx.job.max_attempts
    )

    if still_processing and not timed_out:
        delay = min(60.0, float(2 ** min(ctx.job.attempts, 6)))
        await retry(ctx, "source_processing", delay, spend_attempt=True)

    async with ctx.connection() as conn, transaction(conn):
        try:
            await store.lock_binding(conn, target.id, selected=False)
        except store.BindingUnavailable:
            return {"revoked_or_already_notified": True}
        if await ctx.cancelled(conn):
            return {"cancelled": True}
        for sid in missing_ids:
            await jobs.enqueue(
                conn,
                "channel.notify",
                Notification(
                    target=target.id,
                    kind="job",
                    title=say("deleted_source", target.language, title=sid),
                    body_markdown="",
                    source_id=sid,
                ).model_dump(),
                dedupe_key=f"channel.ready:{payload['inbox_id']}:{sid}",
            )
        for source in records:
            if source["status"] == "ready":
                key = "ready"
            elif _is_still_processing(source) and timed_out:
                key = "timeout_source"
            else:
                key = "failed_source"
            raw_title = str(source["title"] or source["id"])
            short_title = raw_title if len(raw_title) <= 300 else raw_title[:299] + "…"
            await jobs.enqueue(
                conn,
                "channel.notify",
                Notification(
                    target=target.id,
                    kind="job",
                    title=say(key, target.language, title=short_title),
                    body_markdown="",
                    source_id=source["id"],
                ).model_dump(),
                dedupe_key=f"channel.ready:{payload['inbox_id']}:{source['id']}",
            )
        if (
            payload.get("caption")
            and not missing_ids
            and records
            and all(s["status"] == "ready" for s in records)
        ):
            event = Inbound.model_validate(original["event"])
            event.id = f"caption:{original['id']}"
            event.text = payload["caption"]
            event.attachments = []
            event.reply_token = None
            accepted = await store.accept(conn, target, event, require_selected=False)
            if accepted["state"] == "queued":
                await store.save_response(
                    conn, accepted["id"], {"source_ids": payload["source_ids"]}
                )
        original["response"]["source_notified"] = True
        await store.save_response(conn, original["id"], original["response"], completed=True)
    return {"sources": len(records), "missing": len(missing_ids), "timed_out": timed_out}
