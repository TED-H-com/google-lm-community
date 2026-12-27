"""Polling/gateway runner. Polling acknowledges deliveries after their outcomes."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import oracledb

from glm.channels import render
from glm.channels.adapters._http import deadline
from glm.channels.adapters.discord import Discord, _snowflake_time
from glm.channels.adapters.telegram import Telegram
from glm.channels.service import Runtime
from glm.channels.settings import accounts
from glm.channels.text import say
from glm.channels.types import DeliveryError, Inbound, NotebookUnavailableError

logger = logging.getLogger(__name__)

# Telegram returns the earliest unconfirmed updates, at most 100 per request.
_POLL_LIMIT = 100
_RETAINED_LIMIT = 100
_RETAINED_DONE_LIMIT = 100
_PollOutcome = tuple[list[Inbound], list[dict[str, Any]]]


@dataclass
class _PollPending:
    payload: Any
    chat: tuple[str, str | int]
    since: float
    order: int


def _poll_chat(update: Any, update_id: int) -> tuple[str, str | int]:
    """Read ordering identity before parsing; unreadable chats must not block each other."""
    if isinstance(update, dict):
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            message = callback.get("message")
        else:
            message = next(
                (
                    update[k]
                    for k in ("message", "edited_message", "channel_post", "edited_channel_post")
                    if k in update
                ),
                None,
            )
        if isinstance(message, dict) and isinstance(message.get("chat"), dict):
            chat_id = message["chat"].get("id")
            if isinstance(chat_id, (int, str)) and not isinstance(chat_id, bool) and chat_id != "":
                return "chat", str(chat_id)
    return "update", update_id


async def poll(service: Runtime, name: str, adapter: Telegram, stop: asyncio.Event) -> None:
    # Polling invariants (W is the returned window, after reconciliation):
    # 1. Partition: pending holds unfinished payloads in W; retained holds unfinished
    #    payloads outside W; done holds completed outcomes/audited skips. They are
    #    disjoint. Pending plus done covers W until its finished prefix is consumed.
    #    Moves preserve payload, chat, first-seen order/time and retry metadata.
    # 2. Bounds/attempts: pending + done in W <= 100, retained <= 100, done outside
    #    W <= 100 (300 records total). Attempts belong only to unfinished entries
    #    (<= 200), stop at three, and retry a failed third-attempt audit without a
    #    fourth processing attempt. Oldest retained overflow logs loss at WARNING;
    #    oldest outside completion overflow logs at DEBUG. The runtime cache has
    #    its separate 128-entry / 300-second bound.
    # 3. Completion: finish removes unfinished/retry state and records done, or
    #    consumes the runtime outcome immediately if the finished-prefix cursor
    #    already passed its ID. Prefix advancement consumes matching done outcomes.
    #    Completion eviction does not consume runtime outcomes (their cache handles
    #    expiry/eviction); done markers have no TTL.
    # 4. Order: retained work uses first-seen order across ID periods; current work
    #    uses returned order. Older unfinished same-chat work blocks followers,
    #    including a retained follower behind a current head. blocked_chats lasts
    #    one pass; pending/retained history restores order on the next. Logged
    #    overflow loss releases that entry's hold.
    # 5. Cursor/wait: offset advances only through the finished window prefix;
    #    retained work cannot hold it. Send it only above confirmed_offset, the
    #    last successful confirming request; failed requests leave that frontier
    #    unchanged. Omitted offsets confirm nothing. A returned ID below that
    #    frontier starts a new period: rebase both cursors on W, forget outside-W
    #    done history, keep unfinished history. Deferrals cause one interruptible
    #    max(backoff, retry_after) wait per pass.
    offset = 0
    confirmed_offset = 0
    ready = False
    attempts: dict[int, tuple[int, str]] = {}
    # IDs are the done set; retain their acknowledgement data until the offset passes.
    # At most 100 window entries plus 100 completed entries Telegram has dropped.
    done: dict[int, _PollOutcome] = {}
    pending: dict[int, _PollPending] = {}
    retained: dict[int, _PollPending] = {}
    sequence = 0
    held_id: int | None = None
    held_since = 0.0
    stall_logged = False
    last_state: str | None = None
    consecutive_errors = 0

    def set_state(state: str, level: int, msg: str, *args: Any) -> None:
        nonlocal last_state
        state = f"{state}:retained={len(retained)}"
        if state != last_state:
            last_state = state
            logger.log(level, msg + " (retained=%s)", *args, len(retained))

    def next_backoff() -> float:
        nonlocal consecutive_errors
        base = float(service.settings.channel_poll_backoff)
        delay = min(60.0, base * (2 ** min(consecutive_errors, 6)))
        consecutive_errors += 1
        return delay

    def trim_done(window: list[int], *, reserve: bool = False) -> None:
        outside = [uid for uid in done if uid not in window]
        keep = _RETAINED_DONE_LIMIT - int(reserve)
        for update_id in outside[: max(0, len(outside) - keep)]:
            # Dropping this completion is acceptable: Telegram already dropped the update.
            # After a week idle Telegram chooses a random next ID, so the offset may never
            # pass it. This bound, not eventual offset advancement, limits memory use.
            done.pop(update_id)
            logger.debug(
                "Forgetting oldest completed Telegram update %s on account %s: "
                "retained completion limit of %s reached; Telegram already dropped it",
                update_id,
                name,
                _RETAINED_DONE_LIMIT,
            )

    async def finish(update: Any, update_id: int) -> _PollOutcome:
        count, error = attempts.get(update_id, (0, ""))
        if count < 3:
            try:
                events = adapter.receive(update)
                if not events and adapter.last_ignored in {
                    "malformed_payload",
                    "missing_fields",
                    "malformed_event",
                }:
                    await service.audit_skipped_update(name, update_id, adapter.last_ignored)
                results = await service.submit_batch(name, events, acknowledge=False)
                return events, results
            except (oracledb.Error, NotebookUnavailableError, ConnectionError, TimeoutError):
                raise
            except Exception as exc:
                count += 1
                error = type(exc).__name__
                attempts[update_id] = count, error
                if count < 3:
                    raise
        # If auditing itself defers, retry the audit without another processing attempt.
        await service.audit_skipped_update(name, update_id, error)
        logger.warning(
            "Skipping unprocessable update %s on account %s (%s)", update_id, name, error
        )
        return [], []

    while not stop.is_set():
        with suppress(Exception):
            current = service.adapter(name)
            if isinstance(current, Telegram) and current is not adapter:
                adapter = current
                ready = False
        if not ready:
            info = await service.check_account(name)
            if not info.get("healthy"):
                detail = info.get("detail") or "unhealthy"
                set_state(
                    f"unhealthy:{detail}",
                    logging.WARNING,
                    "Telegram account %s is unhealthy (%s); backing off",
                    name,
                    detail,
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=next_backoff())
                continue
            current = service.adapter(name)
            if isinstance(current, Telegram):
                adapter = current
            try:
                await adapter.register()
            except Exception as exc:
                set_state(
                    f"register:{type(exc).__name__}",
                    logging.WARNING,
                    "Telegram command registration failed for %s (%s); backing off",
                    name,
                    type(exc).__name__,
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=next_backoff())
                continue
            ready = True
            consecutive_errors = 0
            set_state("healthy", logging.INFO, "Telegram polling active for account %s", name)
        request: dict[str, Any] = {
            "limit": _POLL_LIMIT,
            "timeout": 25,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset > confirmed_offset:
            request["offset"] = offset
        try:
            updates = await adapter.call(
                "getUpdates",
                request,
                request_timeout=35,
            )
        except DeliveryError as exc:
            if str(exc) in {
                "platform_http_401",
                "platform_http_403",
                "platform_http_404",
                "platform_http_409",
                "telegram_rejected",
            }:
                ready = False
            set_state(
                f"poll_error:{exc}",
                logging.WARNING,
                "Telegram polling unavailable for account %s (%s)",
                name,
                exc,
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=max(next_backoff(), exc.retry_after))
            continue
        except Exception as exc:
            set_state(
                f"poll_error:{type(exc).__name__}",
                logging.WARNING,
                "Telegram polling unavailable for account %s (%s)",
                name,
                type(exc).__name__,
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=next_backoff())
            continue
        if "offset" in request:
            confirmed_offset = offset
        if stop.is_set():
            return
        if not isinstance(updates, list):
            updates = []
        # Do not request beyond this window, even when most of it is already done.
        # Advancing past an unfinished update would silently acknowledge it at Telegram.
        updates = updates[:_POLL_LIMIT]
        window: list[int] = []
        for idx, update in enumerate(updates):
            raw_uid = update.get("update_id") if isinstance(update, dict) else None
            window.append(raw_uid if isinstance(raw_uid, int) else offset + idx)
        if window and min(window) < confirmed_offset:
            # Telegram already confirmed every lower ID in the old period. Only
            # its random ID restart after a week idle can produce one now. The
            # first returned ID is the new baseline; no confirmation is needed
            # until a prefix of this window finishes. Old unfinished work stays.
            logger.info(
                "Telegram account %s rebasing polling cursor from %s to %s for a new ID period",
                name,
                confirmed_offset,
                min(window),
            )
            offset = confirmed_offset = min(window)
            for update_id in list(done):
                if update_id not in window:
                    done.pop(update_id)
        # Absence is not acknowledgement: a completed update might reappear.
        trim_done(window)
        # A previously fetched unfinished payload must outlive Telegram's retention.
        # Keep these separately so they cannot hold Telegram's offset or grow unbounded.
        for update_id in window:
            if update_id in retained:
                pending[update_id] = retained.pop(update_id)
        for update_id in list(pending):
            if update_id in window:
                continue
            entry = pending.pop(update_id)
            if len(retained) >= _RETAINED_LIMIT:
                oldest_id, oldest = min(
                    [*retained.items(), (update_id, entry)], key=lambda item: item[1].order
                )
                retained.pop(oldest_id, None)
                attempts.pop(oldest_id, None)
                logger.warning(
                    "Telegram update %s on account %s, chat %s, held for %.1fs is lost: "
                    "process-only retention limit of %s updates reached",
                    oldest_id,
                    name,
                    oldest.chat,
                    service.clock() - oldest.since,
                    _RETAINED_LIMIT,
                )
                if oldest_id == update_id:
                    continue
            retained[update_id] = entry
            logger.warning(
                "Telegram update %s on account %s, chat %s, held for %.1fs is no longer "
                "returned by Telegram; now kept only in this process (lost on restart)",
                update_id,
                name,
                entry.chat,
                service.clock() - entry.since,
            )
        for update_id, update in zip(window, updates, strict=True):
            if update_id not in done and update_id not in pending:
                pending[update_id] = _PollPending(
                    update, _poll_chat(update, update_id), service.clock(), sequence
                )
                sequence += 1
        blocked_chats: set[tuple[str, str | int]] = set()
        deferred: tuple[str, str, int] | None = None
        retry_after = 0.0
        window_heads: dict[tuple[str, str | int], _PollPending] = {}
        current = [(uid, pending[uid]) for uid in window if uid in pending]
        for _, entry in current:
            window_heads.setdefault(entry.chat, entry)
        # Retained updates precede the window in first-seen order, not numeric ID order:
        # Telegram chooses a random next ID after a week idle. The current window keeps
        # Telegram's returned order, even if an earlier ID was first seen only this pass.
        for update_id, entry in [
            *sorted(retained.items(), key=lambda item: item[1].order),
            *current,
        ]:
            if stop.is_set():
                return
            chat = entry.chat
            if chat in blocked_chats:
                continue
            if update_id in retained:
                head = window_heads.get(chat)
                if head is not None and head.order < entry.order:
                    # Saved followers still wait for a known older head in the window.
                    continue
            elif any(old.chat == chat and old.order < entry.order for old in retained.values()):
                blocked_chats.add(chat)
                continue
            try:
                result = await finish(entry.payload, update_id)
            except Exception as exc:
                blocked_chats.add(chat)
                retry_after = max(retry_after, getattr(exc, "retry_after", 0))
                if deferred is None:
                    kind = (
                        "db_unreachable"
                        if isinstance(
                            exc,
                            (
                                oracledb.Error,
                                NotebookUnavailableError,
                                ConnectionError,
                                TimeoutError,
                            ),
                        )
                        else "update_retry"
                    )
                    deferred = kind, type(exc).__name__, update_id
            else:
                attempts.pop(update_id, None)
                if update_id in retained:
                    retained.pop(update_id)
                else:
                    pending.pop(update_id)
                if update_id < offset:
                    await service.acknowledge_batch(name, *result)
                else:
                    trim_done(window, reserve=update_id not in window)
                    done[update_id] = result
        for update_id in window:
            if update_id not in done:
                break
            offset = max(offset, update_id + 1)
        for update_id in list(done):
            if update_id < offset:
                await service.acknowledge_batch(name, *done.pop(update_id))
        first_unfinished = next((uid for uid in window if uid >= offset and uid not in done), None)
        if first_unfinished != held_id:
            held_id = first_unfinished
            held_since = pending[held_id].since if held_id is not None else 0.0
            stall_logged = False
        if deferred is not None:
            full_stall = (
                len(window) == _POLL_LIMIT
                and window[0] == held_id
                and all(uid in done for uid in window[1:])
            )
            if full_stall:
                set_state(
                    f"window_stalled:{held_id}",
                    logging.DEBUG if stall_logged else logging.WARNING,
                    "Telegram account %s state window_stalled:%s: full polling window; "
                    "update %s held for %.1fs",
                    name,
                    held_id,
                    held_id,
                    service.clock() - held_since,
                )
                stall_logged = True
            else:
                stall_logged = False
                kind, error, update_id = deferred
                set_state(
                    f"{kind}:{update_id}:{error}",
                    logging.WARNING,
                    "Telegram update %s deferred on account %s (%s; %s)",
                    update_id,
                    name,
                    kind,
                    error,
                )
            # One account backoff per pass, including unexpected-error retries.
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=max(next_backoff(), retry_after))
        else:
            consecutive_errors = 0
            set_state("healthy", logging.INFO, "Telegram polling recovered for account %s", name)
            if not updates:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=0.1)


async def discord_receive(
    service: Runtime,
    name: str,
    event: Inbound,
    *,
    reply: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Gateway events have no redelivery acknowledgement; decline explicitly on outage."""
    cached = await service._resolve_cached_route(name, event.chat)
    # Ordinary messages have no locale and the adapter defaults to English. Until
    # a binding is readable, include both languages instead of guessing that preference.
    language = cached[1].language if cached else ("zh-Hant" if event.language == "zh-Hant" else "")
    token = service._command_reply.set(reply)
    try:
        try:
            return await service.receive(name, event)
        except NotebookUnavailableError as exc:
            return await service._reply_unavailable(
                name, event, exc.language or language, gateway=True
            )
    finally:
        service._command_reply.reset(token)


async def discord_gateway(
    service: Runtime, name: str, adapter: Discord, stop: asyncio.Event
) -> None:
    try:
        import discord
        from discord import app_commands
    except ImportError as exc:
        raise ValueError("Install the discord extra: uv sync --extra discord") from exc
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    tree = app_commands.CommandTree(client)

    async def submit(payload: dict[str, Any]) -> None:
        try:
            events = adapter.receive(payload)
        except Exception:
            logger.exception("Discord gateway failed to parse message on account %s", name)
            return
        for event in events:
            try:
                await discord_receive(service, name, event)
            except Exception:
                logger.exception(
                    "Discord gateway failed to process message %s on account %s",
                    event.id,
                    name,
                )
                with suppress(DeliveryError):
                    await service._send_immediate_parts(
                        name,
                        event,
                        render.split(say("error", event.language), adapter.capabilities),
                        f"error:{event.id}",
                    )

    @client.event
    async def on_ready() -> None:
        if client.user:
            adapter.bot_id = str(client.user.id)
        async with deadline():
            await tree.sync()

    @client.event
    async def on_message(message: discord.Message) -> None:
        reference = message.reference.resolved if message.reference else None
        await submit(
            {
                "id": str(message.id),
                "channel_id": str(message.channel.id),
                "guild_id": str(message.guild.id) if message.guild else None,
                "content": message.content,
                "author": {"id": str(message.author.id), "bot": message.author.bot},
                "mentions": [{"id": str(user.id)} for user in message.mentions],
                "referenced_message": {"author": {"id": str(reference.author.id)}}
                if isinstance(reference, discord.Message)
                else {},
                "attachments": [
                    {
                        "id": str(item.id),
                        "filename": item.filename,
                        "url": item.url,
                        "size": item.size,
                        "content_type": item.content_type,
                    }
                    for item in message.attachments
                ],
            }
        )

    def callback(command: str) -> Callable[..., Coroutine[Any, Any, None]]:
        async def invoke(interaction: discord.Interaction, text: str = "") -> None:
            async with deadline():
                await interaction.response.defer(ephemeral=True)
            event = Inbound(
                id=str(interaction.id),
                timestamp=_snowflake_time(interaction.id),
                chat=str(interaction.channel_id),
                user=str(interaction.user.id),
                group=interaction.guild_id is not None,
                text=text if command == "ask" else f"/{command} {text}".strip(),
                language="zh-Hant" if str(interaction.locale).startswith("zh") else "en",
            )

            async def reply(text: str) -> None:
                async with deadline():
                    await interaction.followup.send(render.discord(text), ephemeral=True)

            try:
                result = await discord_receive(service, name, event, reply=reply)
            except Exception:
                logger.exception(
                    "Discord gateway slash command /%s failed on account %s", command, name
                )
                with suppress(Exception):
                    for part in render.split(say("error", event.language), adapter.capabilities):
                        await reply(part)
                return
            text = (
                ("已收到。" if event.language == "zh-Hant" else "Received.")
                if "id" in result
                else ""
            )
            if text:
                for part in render.split(text, adapter.capabilities):
                    await reply(part)

        return invoke

    for command in (
        "ask",
        "help",
        "pair",
        "notebooks",
        "use",
        "new",
        "stop",
        "sources",
        "note",
        "model",
        "digest",
        "status",
        "unbind",
        "language",
    ):
        tree.add_command(
            app_commands.Command(
                name=command, description=f"google-lm /{command}", callback=callback(command)
            )
        )
    task = asyncio.create_task(client.start(adapter.account.token.get_secret_value()))
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
    finally:
        stopping.cancel()
        await client.close()
        task.cancel()
        await asyncio.gather(task, stopping, return_exceptions=True)


async def _run_account(service: Runtime, name: str, stop: asyncio.Event) -> None:
    last_state: str | None = None
    errors = 0

    def set_state(state: str, level: int, msg: str, *args: Any) -> None:
        nonlocal last_state
        if state != last_state:
            last_state = state
            logger.log(level, msg, *args)

    while True:
        try:
            account, adapter = service.account(name), service.adapter(name)
            if isinstance(adapter, Telegram):
                if account.mode == "webhook":
                    if not service.settings.public_url:
                        raise ValueError("Telegram webhook mode requires GLM_PUBLIC_URL")
                    await adapter.check()
                    await adapter.register()
                    await adapter.call(
                        "setWebhook",
                        {
                            "url": (
                                service.settings.public_url.rstrip("/")
                                + f"/channels/telegram/{name}"
                            ),
                            "secret_token": account.secret.get_secret_value(),
                            "allowed_updates": ["message", "callback_query"],
                        },
                    )
                    set_state(
                        "webhook_active",
                        logging.INFO,
                        "Telegram webhook registered for account %s",
                        name,
                    )
                    return
                await poll(service, name, adapter, stop)
                return
            if isinstance(adapter, Discord):
                set_state("discord_starting", logging.INFO, "Starting Discord gateway for %s", name)
                await discord_gateway(service, name, adapter, stop)
                if stop.is_set():
                    return
            elif hook := getattr(adapter, "run", None):
                await hook(service, name, stop)
                if stop.is_set():
                    return
            else:
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors += 1
            set_state(
                f"error:{type(exc).__name__}:{exc}",
                logging.WARNING,
                "Channel account %s runner error (%s); backing off",
                name,
                type(exc).__name__,
            )
            if stop.is_set():
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    stop.wait(),
                    timeout=min(
                        60, service.settings.channel_poll_backoff * 2 ** min(errors - 1, 6)
                    ),
                )


async def run(service: Runtime, selected: list[str], stop: asyncio.Event) -> None:
    names = selected or list(accounts(service.settings))
    tasks = [asyncio.create_task(_run_account(service, name, stop)) for name in names]
    try:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.close()
