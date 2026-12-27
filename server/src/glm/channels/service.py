"""Ingress routing and worker conversations. No DB connection spans network/model calls."""

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import oracledb

from glm.answer.service import Answers
from glm.answer.types import Message, MessageRequest
from glm.asyncio_tools import StreamPump, protected
from glm.channels import render
from glm.channels.adapters import build
from glm.channels.adapters.telegram import Telegram
from glm.channels.settings import Account, ChannelSettings, accounts
from glm.channels.text import command, say
from glm.channels.types import (
    Binding,
    Channel,
    DeliveryError,
    Inbound,
    NotebookUnavailableError,
)
from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.jobs.errors import public_failure
from glm.llm.base import ChatModel, Delta, Final, ModelError, Options, Turn
from glm.llm.profiles import Profiles
from glm.store import audit, chat, ingestion, jobs, sources
from glm.store import channels as store

logger = logging.getLogger(__name__)

# Platform clocks and the clock that writes selected_at can differ by this much.
SELECTION_EVENT_MARGIN = timedelta(seconds=10)

type Lookup = tuple[str, dict[str, Any] | None, list[Binding]]


class _LoggedModel:
    def __init__(self, inner: ChatModel) -> None:
        self._inner = inner

    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        try:
            async with aclosing(self._inner.stream(system, turns, options)) as gen:
                async for item in gen:
                    yield item
        except (ModelError, TimeoutError, asyncio.CancelledError, GeneratorExit):
            raise
        except Exception:
            logger.exception("Unexpected error during channel model stream")
            raise


class _ChannelProfiles(Profiles):
    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if name == "build":
            return lambda profile: (
                result
                if isinstance(result := value(profile), _LoggedModel)
                else _LoggedModel(result)
            )
        return value


@dataclass
class Location:
    slug: str
    bindings: list[Binding]
    status: Literal["bound", "not_bound", "unknown"] = "not_bound"
    receipt: dict[str, Any] | None = None


class _AcceptanceUnknown(Exception):
    def __init__(self, slug: str) -> None:
        self.slug = slug


type IngressPhase = Literal["lookup", "resolving", "accepting", "unknown", "declining"]


@dataclass
class _IngressProgress:
    answered: bool = False
    phase: IngressPhase = "lookup"
    deadline: float = 0.0
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class Runtime:
    def __init__(
        self,
        registry: DatabaseRegistry,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.registry = registry
        self.clock: Callable[[], float] = clock or (lambda: time.monotonic())
        self.settings = ChannelSettings()
        self.answers = Answers(registry, profiles=_ChannelProfiles())
        self.unknown: dict[tuple[str, str], float] = {}
        self.skipped_updates: list[dict[str, Any]] = []
        self._adapters: dict[str, tuple[Account, Channel]] = {}
        self._routes: dict[tuple[str, str], tuple[float, str, Binding]] = {}
        self._unreachable: dict[str, tuple[float, int]] = {}
        self._pending_deselections: dict[tuple[str, str, str], tuple[datetime, str]] = {}
        self._deselection_locks: dict[str, asyncio.Lock] = {}
        self._selection_retry_task: asyncio.Task[None] | None = None
        self._selection_retry_interval = 1.0
        self._bindings: dict[tuple[str, str, str], tuple[float, dict[str, Any], Binding]] = {}
        self._cmd_chat_hits: dict[tuple[str, str], list[float]] = {}
        self._cmd_account_hits: dict[str, list[float]] = {}
        self._unavailable_chats: dict[tuple[str, str], tuple[float, list[Location]]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._ingress: dict[tuple[str, str, str], asyncio.Task[dict[str, Any]]] = {}
        self._ingress_progress: dict[tuple[str, str, str], _IngressProgress] = {}
        self._accepted_ingress: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
        self._unknown_ingress: dict[tuple[str, str, str], tuple[float, str]] = {}
        # The message key of the acceptance attempt running in this context.
        self._retry_ingress: ContextVar[tuple[str, str, str] | None] = ContextVar(
            "channel_retry_ingress", default=None
        )
        # Attempts in deliveries left unacknowledged (503, cancellation, or failed batch).
        self._ingress_deferred: set[tuple[str, str, str]] = set()
        # Once a terminal reply starts, a deadline must not also announce pending work.
        self._ingress_replying: set[tuple[str, str, str]] = set()
        self._command_reply: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar(
            "channel_command_reply", default=None
        )
        self._ingress_notices: dict[tuple[str, str, str], float] = {}

    def record_skipped_update(
        self, account: str, update_id: int | str, error_class: str
    ) -> dict[str, Any]:
        entry = {"account": account, "update_id": update_id, "error_class": error_class}
        if len(self.skipped_updates) >= 1000:
            del self.skipped_updates[:500]
        self.skipped_updates.append(entry)
        return entry

    async def audit_skipped_update(
        self, account: str, update_id: int | str, error_class: str
    ) -> dict[str, Any]:
        entry = self.record_skipped_update(account, update_id, error_class)
        entries = await self.registry.entries()
        written = False
        for slug in entries:
            if not await self._can_reach(slug):
                continue
            try:
                async with asyncio.timeout(self.settings.channel_lookup_timeout):
                    async with self.registry.connection(slug) as conn, transaction(conn):
                        await audit.append(
                            conn,
                            f"channel:{account}",
                            "channel.update_skipped",
                            target_kind="channel_update",
                            target_id=str(update_id),
                            detail=entry,
                        )
                    written = True
            except Exception:
                continue
        if not written:
            raise NotebookUnavailableError("Cannot durably record skipped update")
        return entry

    def _runner_changes(
        self, name: str, account: Account, webhook_active: bool | None
    ) -> list[str]:
        if account.channel == "telegram":
            if account.mode == "webhook":
                if self.settings.public_url:
                    url = self.settings.public_url.rstrip("/") + f"/channels/telegram/{name}"
                    return ["setMyCommands(en, zh)", f"setWebhook({url})"]
                return ["setMyCommands(en, zh)", "error: requires GLM_PUBLIC_URL for setWebhook"]
            changes = ["setMyCommands(en, zh)", "getUpdates(long-polling)"]
            if webhook_active:
                changes.append("blocked: active Telegram webhook must be deleted before polling")
            return changes
        if account.channel == "discord":
            return [
                "connect_gateway(Intents.message_content=True)",
                "sync_slash_commands(14 commands)",
            ]
        return [f"none (HTTP webhook ingress at /channels/{account.channel}/{name})"]

    async def check_account(self, name: str, *, limit: float = 2.0) -> dict[str, Any]:
        account = self.account(name)
        adapter = self.adapter(name)
        base: dict[str, Any] = {
            "name": name,
            "channel": account.channel,
            "mode": account.mode,
            "healthy": None,
            "bot_id": account.bot_id,
            "bot_name": account.bot_name,
            "webhook": None,
            "webhook_url": "",
            "runner_changes": self._runner_changes(name, account, None),
            "detail": None,
        }
        try:
            async with asyncio.timeout(limit):
                state = await adapter.check()
        except DeliveryError as exc:
            if str(exc) in {
                "platform_http_401",
                "platform_http_403",
                "platform_http_404",
                "telegram_rejected",
            }:
                return {**base, "healthy": False, "detail": "wrong token"}
            return {**base, "healthy": False, "detail": "platform not reachable"}
        except Exception:
            return {**base, "healthy": False, "detail": "platform not reachable"}
        result = {**base, **state}
        result["runner_changes"] = self._runner_changes(name, account, result.get("webhook"))
        if account.channel == "telegram" and account.mode == "polling" and result.get("webhook"):
            result["healthy"] = False
            result["detail"] = "a webhook is configured but this account polls"
        return result

    async def self_test(
        self,
        name: str,
        *,
        chat: str | None = None,
        slug: str | None = None,
        limit: float = 5.0,
    ) -> dict[str, Any]:
        result = await self.check_account(name, limit=limit)
        if not chat:
            return result
        adapter = self.adapter(name)
        event = Inbound(id=f"selftest-{int(time.time())}", chat=chat)
        if slug:
            async with self.registry.connection(slug) as conn:
                matches = await store.bindings(conn, name, chat)
            if not matches:
                raise ValueError(f"Chat {chat} is not paired on account {name} in notebook {slug}")
            matched_slug, binding = slug, matches[0]
        else:
            locations = await self.locate(name, event)
            choices = sorted(
                ((b.selected_at, loc.slug, b) for loc in locations for b in loc.bindings),
                key=lambda item: (item[0], item[2].id),
                reverse=True,
            )
            if not choices:
                raise ValueError(f"Chat {chat} is not paired on account {name}")
            _, matched_slug, binding = choices[0]
        if not result.get("healthy"):
            result["test_message"] = {
                "chat": chat,
                "notebook": matched_slug,
                "sent": False,
                "edited": False,
                "detail": result.get("detail") or "account unhealthy",
            }
            return result
        zh = binding.language == "zh-Hant"
        send_text = "頻道自我測試：訊息已傳送。" if zh else "Channel self-test: message sent."
        key = f"selftest:{name}:{chat}:{int(time.time() * 1000)}"
        if not await self.binding_live(matched_slug, binding.id):
            raise ValueError(say("binding_inactive", binding.language))
        message_id = await adapter.send(event, send_text, suggestions=[], key=key)
        edited = False
        if adapter.capabilities.edits:
            edit_text = (
                "頻道自我測試：訊息已傳送並編輯完成。"
                if zh
                else "Channel self-test: message sent and edited."
            )
            if not await self.binding_live(matched_slug, binding.id):
                raise ValueError(say("binding_inactive", binding.language))
            await adapter.edit(event, message_id, edit_text, suggestions=[], key=key)
            edited = True
        result["test_message"] = {
            "chat": chat,
            "notebook": matched_slug,
            "message_id": message_id,
            "sent": True,
            "edited": edited,
        }
        return result

    async def binding_live(
        self, slug: str, identity: str, *, delivery_id: str | None = None
    ) -> bool:
        async with self.registry.connection(slug) as conn:
            try:
                target = await store.binding(conn, identity)
                if target.revoked_at is not None:
                    return False
                if delivery_id is not None:
                    item = await store.delivery(conn, delivery_id)
                    return item["binding_id"] == identity and item["state"] == "pending"
            except KeyError:
                return False
        return True

    def account(self, name: str) -> Account:
        configured = accounts(self.settings)
        if name not in configured:
            raise KeyError("Channel account not configured")
        return configured[name]

    def adapter(self, name: str) -> Channel:
        account = self.account(name)
        cached = self._adapters.get(name)
        if cached is None or cached[0] != account:
            if cached is not None:
                from glm.channels.adapters import _http

                key = getattr(cached[1], "client_key", None)
                if key:
                    with suppress(RuntimeError):
                        asyncio.get_running_loop().create_task(_http.close_client(key))
            cached = account, build(account)
            self._adapters[name] = cached
        return cached[1]

    async def close(self) -> None:
        from glm.channels.adapters import _http

        self._closing = True
        if self._selection_retry_task is not None:
            self._selection_retry_task.cancel()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.channel_shutdown_timeout
        # Reserve the final fifth (at most one second) for cancellation and adapters.
        drain_until = deadline - min(1.0, self.settings.channel_shutdown_timeout / 5)
        try:
            while tasks := set(self._ingress.values()) | self._background_tasks:
                remaining = drain_until - loop.time()
                if remaining <= 0:
                    break
                _, pending = await asyncio.wait(tasks, timeout=remaining)
                if pending:
                    break
        finally:

            async def cleanup() -> None:
                tasks = set(self._ingress.values()) | self._background_tasks
                for task in tasks:
                    if not task.done():
                        task.cancel()
                self._adapters.clear()
                closing = asyncio.create_task(_http.close_all())
                tasks.add(closing)
                # wait_for/gather would wait for Oracle's shielded cancellation cleanup.
                _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - loop.time()))
                for task in pending:
                    task.cancel()
                if pending:
                    logger.warning(
                        "Channel shutdown deadline left %s tasks cancelling", len(pending)
                    )

            try:
                await protected(cleanup())
            finally:
                self._closing = False

    def _mark_unreachable(self, slug: str) -> None:
        self._unreachable[slug] = (self.clock(), self.registry.generation(slug))

    def _known_unreachable(self, slug: str) -> bool:
        marked = self._unreachable.get(slug)
        return (
            marked is not None
            and self.clock() - marked[0] < 10.0
            and marked[1] == self.registry.generation(slug)
        )

    async def _has_reachable_notebook(self) -> bool:
        # Current knowledge only: no new network probe on a cached partial outage.
        return any(not self._known_unreachable(slug) for slug in await self.registry.entries())

    async def _can_reach(self, slug: str) -> bool:
        if self._known_unreachable(slug):
            return False
        if self.registry.has_open_sessions(slug):
            return True
        entries = await self.registry.entries()
        config = entries.get(slug)
        if config is None:
            return False
        if not config.wallet_dir:
            host_part = config.dsn.split("/", 1)[0]
            if ":" in host_part:
                host, _, port_str = host_part.rpartition(":")
                if host and port_str.isdigit():
                    try:
                        _, writer = await asyncio.wait_for(
                            asyncio.open_connection(host, int(port_str)),
                            timeout=self.settings.channel_lookup_timeout,
                        )
                        writer.close()
                        with suppress(Exception):
                            await writer.wait_closed()
                    except Exception:
                        self._mark_unreachable(slug)
                        return False
        return True

    def _evict_chat_cache(self, account: str, chat_id: str) -> None:
        self._routes.pop((account, chat_id), None)
        self._unavailable_chats.pop((account, chat_id), None)
        for k in [k for k in self._bindings if k[1] == account and k[2] == chat_id]:
            self._bindings.pop(k, None)

    def _cache_route(self, account: str, chat_id: str, slug: str, target: Binding) -> None:
        # A freshly read/committed binding supersedes an earlier failed peer probe.
        self._unreachable.pop(slug, None)
        key = (account, chat_id)
        now_mono = self.clock()
        if len(self._routes) >= 10000 and key not in self._routes:
            ttl = self.settings.channel_route_ttl
            self._routes = {k: v for k, v in self._routes.items() if now_mono - v[0] < ttl}
        if len(self._routes) < 10000 or key in self._routes:
            self._routes[key] = (now_mono, slug, target)
        self.unknown.pop(key, None)

    def _update_cached_binding(
        self, account: str, chat_id: str, slug: str, target: Binding
    ) -> None:
        self._unreachable.pop(slug, None)
        key = (account, chat_id)
        existing = self._routes.get(key)
        stamp = existing[0] if existing is not None and existing[1] == slug else self.clock()
        self._routes[key] = (stamp, slug, target)
        self.unknown.pop(key, None)

    def _record_unknown(self, key: tuple[str, str], stamp: float) -> None:
        if len(self.unknown) >= 10000 and key not in self.unknown:
            self.unknown = {k: v for k, v in self.unknown.items() if stamp - v < 60}
        if len(self.unknown) < 10000 or key in self.unknown:
            self.unknown[key] = stamp

    def _allow_command_scan(self, account: str, chat_id: str) -> bool:
        now_mono = self.clock()
        chat_key = (account, chat_id)
        chat_hits = [t for t in self._cmd_chat_hits.get(chat_key, ()) if now_mono - t < 60.0]
        acct_hits = [t for t in self._cmd_account_hits.get(account, ()) if now_mono - t < 60.0]
        if (
            len(chat_hits) >= self.settings.channel_command_chat_limit
            or len(acct_hits) >= self.settings.channel_command_account_limit
        ):
            self._cmd_chat_hits[chat_key] = chat_hits
            self._cmd_account_hits[account] = acct_hits
            return False
        chat_hits.append(now_mono)
        acct_hits.append(now_mono)
        if len(self._cmd_chat_hits) >= 10000 and chat_key not in self._cmd_chat_hits:
            self._cmd_chat_hits = {
                k: [t for t in v if now_mono - t < 60.0]
                for k, v in self._cmd_chat_hits.items()
                if any(now_mono - t < 60.0 for t in v)
            }
        if len(self._cmd_chat_hits) < 10000 or chat_key in self._cmd_chat_hits:
            self._cmd_chat_hits[chat_key] = chat_hits
        self._cmd_account_hits[account] = acct_hits
        return True

    async def _require_routing_ready(self, slug: str) -> None:
        # An earlier outage must not hide a notebook that is answering again.
        cached = self.registry._readiness.get(slug)
        retry = cached is not None and cached[1].state == "unreachable"
        if (await self.registry.probe(slug, force=retry)).state != "ready":
            raise NotebookUnavailableError("Notebook is not ready for channel routing")

    def _remember_deselection(
        self, slug: str, account: str, chat_id: str, selected_at: datetime, winner_id: str
    ) -> None:
        key = slug, account, chat_id
        candidate = selected_at, winner_id
        if key not in self._pending_deselections or candidate > self._pending_deselections[key]:
            self._pending_deselections[key] = candidate

    def _finish_deselection(self, key: tuple[str, str, str], winner: tuple[datetime, str]) -> None:
        # A newer selection may have arrived while the read or write was in flight.
        if self._pending_deselections.get(key) == winner:
            self._pending_deselections.pop(key)
        self._bindings.pop(key, None)
        slug, account, chat_id = key
        chat_key = account, chat_id
        self._unavailable_chats.pop(chat_key, None)
        route = self._routes.get(chat_key)
        if route is not None and route[1] == slug:
            self._routes.pop(chat_key, None)

    async def _read_peer_bindings(
        self, conn: Connection, slug: str, account: str, chat_id: str
    ) -> list[Binding]:
        key = slug, account, chat_id
        winner = self._pending_deselections.get(key)
        row = await store.peer_binding_row(conn, account, chat_id)
        if row is None:
            self._bindings.pop(key, None)
            if winner:
                self._finish_deselection(key, winner)
            return []

        # Reuse validation only for an identical row. Even a warm cache cannot
        # establish that the fence is still open or that a binding still exists.
        now_mono = self.clock()
        ttl = min(1.0, self.settings.channel_route_ttl)
        cached = self._bindings.get(key)
        if cached and now_mono - cached[0] < ttl and row == cached[1]:
            binding = cached[2]
        else:
            binding = Binding.model_validate(row)
            if len(self._bindings) >= 10000 and key not in self._bindings:
                self._bindings = {k: v for k, v in self._bindings.items() if now_mono - v[0] < ttl}
            if len(self._bindings) < 10000 or key in self._bindings:
                self._bindings[key] = now_mono, row, binding
        if winner and not binding.is_selected:
            self._finish_deselection(key, winner)
        return [binding]

    async def _ready_peer_bindings(
        self, slug: str, account: str, chat_id: str, bound: list[Binding], *, require_ready: bool
    ) -> list[Binding]:
        # The caller released the read session so even a one-session pool can probe.
        if bound or require_ready:
            await self._require_routing_ready(slug)
        key = slug, account, chat_id
        if key in self._pending_deselections and any(b.is_selected for b in bound):
            async with self.registry.connection(slug) as conn:
                await self._apply_pending_deselections(slug, conn, chats={(account, chat_id)})
                return await self._read_peer_bindings(conn, *key)
        return bound

    async def _clean_up_selections(self, slug: str, *, chat: tuple[str, str] | None = None) -> None:
        chats = (
            [chat]
            if chat is not None
            else [key[1:] for key in self._pending_deselections if key[0] == slug]
        )
        # Clear empty chats even if another chat on the same peer needs a migration.
        selected: set[tuple[str, str]] = set()
        async with self.registry.connection(slug) as conn:
            for account, chat_id in chats:
                bound = await self._read_peer_bindings(conn, slug, account, chat_id)
                if any(binding.is_selected for binding in bound):
                    selected.add((account, chat_id))
        if selected:
            await self._require_routing_ready(slug)
            async with self.registry.connection(slug) as conn:
                await self._apply_pending_deselections(slug, conn, chats=selected)

    async def _apply_pending_deselections(
        self, slug: str, conn: Connection, *, chats: set[tuple[str, str]] | None = None
    ) -> None:
        def matches(key: tuple[str, str, str]) -> bool:
            return key[0] == slug and (chats is None or key[1:] in chats)

        if not any(matches(key) for key in self._pending_deselections):
            return
        lock = self._deselection_locks.setdefault(slug, asyncio.Lock())
        async with lock:
            while True:
                pending = [
                    (key, winner)
                    for key, winner in self._pending_deselections.items()
                    if matches(key)
                ]
                if not pending:
                    return
                for key, winner in pending:
                    if self._pending_deselections.get(key) != winner:
                        continue
                    _, account, chat_id = key
                    selected_at, winner_id = winner
                    async with transaction(conn):
                        await store.deselect(
                            conn, account, chat_id, before_or_at=selected_at, winner_id=winner_id
                        )
                    self._finish_deselection(key, winner)

    def _schedule_deselection_retries(self) -> None:
        if self._closing or not self._pending_deselections:
            return
        if self._selection_retry_task is None or self._selection_retry_task.done():
            self._selection_retry_task = asyncio.create_task(self._retry_deselections())
            self._background_tasks.add(self._selection_retry_task)
            self._selection_retry_task.add_done_callback(self._background_tasks.discard)

    async def _retry_deselections(self) -> None:
        async def retry(slug: str) -> None:
            try:
                async with asyncio.timeout(self.settings.channel_lookup_timeout):
                    await self._clean_up_selections(slug)
                self._unreachable.pop(slug, None)
            except Exception:
                self._mark_unreachable(slug)

        while self._pending_deselections and not self._closing:
            await asyncio.sleep(self._selection_retry_interval)
            try:
                entries = await self.registry.entries()
                slugs = {key[0] for key in self._pending_deselections if key[0] in entries}
                await asyncio.gather(*(retry(slug) for slug in slugs))
            except Exception:
                logger.exception("Could not retry channel selection cleanup")

    async def deselect_others(
        self,
        selected_slug: str,
        account: str,
        chat_id: str,
        selected_at: datetime,
        winner_id: str = "",
    ) -> list[str]:
        entries = await self.registry.entries()
        other_slugs = [s for s in entries if s != selected_slug]
        unreachable: list[str] = []
        for other_slug in other_slugs:
            self._remember_deselection(other_slug, account, chat_id, selected_at, winner_id)

        async def _deselect_one(other_slug: str) -> None:
            self._bindings.pop((other_slug, account, chat_id), None)
            try:
                async with asyncio.timeout(self.settings.channel_lookup_timeout):
                    await self._clean_up_selections(other_slug, chat=(account, chat_id))
                self._unreachable.pop(other_slug, None)
            except Exception:
                self._mark_unreachable(other_slug)
                unreachable.append(other_slug)

        try:
            if other_slugs:
                await asyncio.gather(*(_deselect_one(s) for s in other_slugs))
        finally:
            self._schedule_deselection_retries()
        return unreachable

    async def propagate_selection(self, slug: str, target: Binding) -> None:
        self._evict_chat_cache(target.account, target.chat_id)
        self._cache_route(target.account, target.chat_id, slug, target)
        await self.deselect_others(
            slug, target.account, target.chat_id, target.selected_at, target.id
        )

    async def _resolve_cached_route(self, account: str, chat_id: str) -> tuple[str, Binding] | None:
        key = (account, chat_id)
        cached = self._routes.get(key)
        if cached is not None and self.clock() - cached[0] < self.settings.channel_route_ttl:
            return cached[1], cached[2]
        self._routes.pop(key, None)
        return None

    def _fallback_language(self, account: str, event: Inbound) -> str:
        """The language for a chat whose binding cannot be read; "" means both.

        LINE supplies no locale and ordinary Discord messages default to English, so
        neither says what the person reads.
        """
        channel = self.account(account).channel
        if channel == "line" or (channel == "discord" and event.language != "zh-Hant"):
            return ""
        return event.language

    def _deferred_to_platform(self) -> bool:
        """An unacknowledged delivery leaves this attempt to platform redelivery.

        Only explicitly proven no-write declines may start after deferral. A write
        with an unknown outcome must still be resolved through its receipt.
        """
        key = self._retry_ingress.get()
        return key is not None and key in self._ingress_deferred

    def _progress(self) -> _IngressProgress | None:
        key = self._retry_ingress.get()
        return self._ingress_progress.get(key) if key is not None else None

    def _phase(self, phase: IngressPhase) -> None:
        if progress := self._progress():
            progress.phase = phase
            progress.changed.set()

    def _proven_no_write(self, account: str, event: Inbound) -> bool:
        if (account, event.chat, event.id) in self._unknown_ingress:
            return False
        progress = self._progress()
        return progress is None or progress.phase in {"lookup", "resolving", "declining"}

    async def _send_immediate_parts(
        self,
        account: str,
        event: Inbound,
        parts: list[str],
        key: str,
        reply: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        adapter = self.adapter(account)
        for index, part in enumerate(parts):
            if reply is not None:
                await reply(part)
            else:
                await adapter.send(
                    event if index == 0 else event.model_copy(update={"reply_token": None}),
                    part,
                    suggestions=[],
                    key=key if index == 0 else f"{key}:{index}",
                )

    async def _send_reply(
        self,
        account: str,
        event: Inbound,
        text: str,
        *,
        key: str,
        language: str,
        unconfirmed: bool = False,
        no_write: bool = False,
    ) -> list[str]:
        safe_decline = no_write and self._proven_no_write(account, event)
        if self._deferred_to_platform() and not (unconfirmed or safe_decline):
            raise NotebookUnavailableError("Channel delivery was deferred", language)
        if safe_decline:
            self._phase("declining")
        if self._deferred_to_platform():
            event = event.model_copy(update={"reply_token": None})
        attempt = self._retry_ingress.get()
        if attempt is not None:
            self._ingress_replying.add(attempt)
        parts = render.split(text, self.adapter(account).capabilities)
        try:
            await self._send_immediate_parts(account, event, parts, key, self._command_reply.get())
        except DeliveryError as exc:
            if not exc.permanent:
                raise NotebookUnavailableError(
                    "Channel reply delivery failed", language, retry_after=exc.retry_after
                ) from exc
            logger.warning(
                "Permanent channel reply failure on account %s, chat %s, message %s: %s",
                account,
                event.chat,
                event.id,
                exc,
            )
        return parts

    async def _reply_unavailable(
        self,
        account: str,
        event: Inbound,
        language: str,
        *,
        slug: str | None = None,
        available: list[str] | None = None,
        gateway: bool = False,
        no_write: bool = False,
    ) -> dict[str, Any]:
        if (account, event.chat, event.id) in self._unknown_ingress:
            return await self._reply_unconfirmed(account, event)
        safe_decline = no_write and self._proven_no_write(account, event)
        if self._deferred_to_platform() and not safe_decline:
            raise NotebookUnavailableError("Notebook acceptance is pending", language)
        if not gateway and not await self._has_reachable_notebook():
            raise NotebookUnavailableError("No notebook databases are reachable", language)
        avail = [s for s in (available or []) if s != slug and not self._known_unreachable(s)]
        if avail:
            commands = ", ".join(f"/use {s}" for s in avail)
            key, values = "unavailable_switch", {"commands": commands}
        else:
            key, values = "unavailable", {}
        text = (
            say(key, language, **values)
            if language
            else say(key, "zh-Hant", **values) + "\n" + say(key, "en", **values)
        )
        parts = await self._send_reply(
            account,
            event,
            text,
            key=f"unavailable:{event.id}",
            language=language,
            no_write=safe_decline,
        )
        result: dict[str, Any] = {"state": "unavailable", "response": {"parts": parts}}
        if slug:
            result["notebook"] = slug
        return result

    async def _reply_unpaired(
        self, account: str, event: Inbound, kind: str = "pair", *, unbound: bool = True
    ) -> dict[str, Any]:
        language = self._fallback_language(account, event)
        if not await self._has_reachable_notebook():
            raise NotebookUnavailableError("No notebook databases are reachable", language)
        text = say(kind, language) if language else say(kind, "zh-Hant") + "\n" + say(kind, "en")
        parts = await self._send_reply(
            account, event, text, key=f"unknown:{event.id}", language=language
        )
        chat_key = account, event.chat
        if not unbound:
            self.unknown.pop(chat_key, None)
        stamp = self.clock()
        last_unknown = self.unknown.get(chat_key)
        if unbound and (last_unknown is None or stamp - last_unknown > 60):
            self._record_unknown(chat_key, stamp)
        return {"state": "unpaired", "response": {"parts": parts}}

    async def _reply_unconfirmed(self, account: str, event: Inbound) -> dict[str, Any]:
        language = self._fallback_language(account, event)
        text = (
            say("retrying", language)
            if language
            else say("retrying", "zh-Hant") + "\n" + say("retrying", "en")
        )
        parts = await self._send_reply(
            account,
            event.model_copy(update={"reply_token": None}),
            text,
            key=f"pending:{account}:{event.chat}:{event.id}",
            language=language,
            unconfirmed=True,
        )
        return {"state": "unconfirmed", "response": {"parts": parts}}

    async def locate(self, account: str, event: Inbound) -> list[Location]:
        pairing = command(event.text)[0] == "pair"

        async def lookup(slug: str) -> Location:
            try:
                if not await self._can_reach(slug):
                    return Location(slug, [], "unknown")
                async with asyncio.timeout(self.settings.channel_database_timeout):
                    async with self.registry.connection(slug) as conn:
                        bound = await self._read_peer_bindings(conn, slug, account, event.chat)
                    # An unbound notebook can still own a pairing code.
                    bound = await self._ready_peer_bindings(
                        slug, account, event.chat, bound, require_ready=pairing
                    )
                    self._unreachable.pop(slug, None)
                    return Location(slug, bound, "bound" if bound else "not_bound")
            except Exception:
                logger.info("Channel lookup unavailable for notebook %s", slug)
                self._mark_unreachable(slug)
                return Location(slug, [], "unknown")

        slugs = list(await self.registry.entries())
        locations = list(await asyncio.gather(*(lookup(slug) for slug in slugs)))
        selected = [
            (binding.selected_at, location.slug, binding)
            for location in locations
            for binding in location.bindings
            if binding.is_selected
        ]
        if len(selected) > 1:
            _, slug, target = max(selected, key=lambda item: (item[0], item[2].id))
            await self.propagate_selection(slug, target)
        return locations

    async def queue_text(
        self,
        conn: Connection,
        binding: Binding,
        event: Inbound,
        key: str,
        text: str,
        *,
        kind: str = "reply",
        suggestions: list[str] | None = None,
        preview_id: str | None = None,
    ) -> list[str]:
        parts = render.split(text, self.adapter(binding.account).capabilities)
        previous = None
        for index, part in enumerate(parts):
            context: dict[str, Any] = {
                "event": event.model_dump(),
                "suggestions": (suggestions or []) if index == len(parts) - 1 else [],
                "after_delivery": previous,
            }
            if isinstance(part, render.AnswerText):
                context["discord_references"] = part.references
                part = part.body or " "  # Oracle treats an empty string as NULL.
            # LINE reply tokens are one-shot; later parts always use push.
            if index:
                context["event"]["reply_token"] = None
            if index == 0 and preview_id:
                context["edit_id"] = preview_id
            previous = await store.queue_delivery(
                conn, binding, f"{key}:{index}", part, kind, context
            )
        return parts

    async def immediate(
        self,
        slug: str,
        binding: Binding,
        event: Inbound,
        text: str,
        *,
        require_selected: bool = True,
    ) -> dict[str, Any]:
        async with self._accepting(slug, binding.account, event) as conn:
            old = await store.receipt(conn, binding.account, event)
            if old:
                return {"notebook": slug, **old}
            response = {"parts": render.split(text, self.adapter(binding.account).capabilities)}
            receipt = await store.accept(
                conn, binding, event, response, require_selected=require_selected
            )
            await self.queue_text(conn, binding, event, receipt["id"], text)
        return {"notebook": slug, **receipt}

    @asynccontextmanager
    async def ingress_connection(self, slug: str):
        # Bound acquisition separately. Never cancel a receipt's commit because the
        # platform stopped waiting: a late commit must still be acknowledged/deduped.
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self.settings.channel_database_timeout):
                conn = await stack.enter_async_context(self.registry.connection(slug))
            yield conn

    @asynccontextmanager
    async def _accepting(
        self, slug: str, account: str, event: Inbound, *, check_binding_first: bool = False
    ) -> AsyncIterator[Connection]:
        # Acquisition cannot have written this message. Once the transaction starts,
        # conservatively retain uncertainty even if rollback/commit acknowledgement fails.
        acquired = False
        self._phase("accepting")
        try:
            async with self.ingress_connection(slug) as conn:
                acquired = True
                async with transaction(conn):
                    yield conn
        except asyncio.CancelledError:
            if acquired:
                self._remember_unknown((account, event.chat, event.id), slug)
                self._phase("unknown")
            raise
        except store.BindingUnavailable as exc:
            if check_binding_first:
                self._phase("resolving")
                raise  # The first operation rejected the binding without a write.
            self._phase("unknown")
            raise _AcceptanceUnknown(slug) from exc
        except Exception as exc:
            if acquired:
                self._phase("unknown")
                raise _AcceptanceUnknown(slug) from exc
            self._phase("resolving")
            raise

    def _notice_pending(self, account: str, event: Inbound, language: str) -> None:
        if self._closing:
            return
        if len(self._background_tasks) >= 128:
            logger.warning("Skipping channel pending notice: background task limit reached")
            return
        key = account, event.chat, event.id
        now_mono = self.clock()
        self._ingress_notices = {
            k: stamp for k, stamp in self._ingress_notices.items() if now_mono - stamp < 300
        }
        if key in self._ingress_notices or key in self._ingress_replying:
            return
        if len(self._ingress_notices) >= 10000:
            self._ingress_notices.pop(next(iter(self._ingress_notices)))
        self._ingress_notices[key] = now_mono

        async def notify() -> None:
            task = self._ingress.get(key)
            if key in self._ingress_replying or (
                task is not None
                and task.done()
                and not task.cancelled()
                and task.exception() is None
            ):
                return
            kind = (
                "retrying"
                if self.account(account).channel in {"telegram", "line"}
                else "retry_webhook"
            )
            try:
                # Do not consume LINE's one-shot reply token before the durable answer.
                text = (
                    say(kind, language)
                    if language
                    else say(kind, "zh-Hant") + "\n" + say(kind, "en")
                )
                await self._send_immediate_parts(
                    account,
                    event.model_copy(update={"reply_token": None}),
                    render.split(text, self.adapter(account).capabilities),
                    f"pending:{account}:{event.chat}:{event.id}",
                )
            except DeliveryError:
                self._ingress_notices.pop(key, None)

        task = asyncio.create_task(notify())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _remember_outcome(self, key: tuple[str, str, str], result: dict[str, Any]) -> None:
        if key in self._accepted_ingress:
            return
        if len(self._accepted_ingress) >= 128:
            self._accepted_ingress.pop(next(iter(self._accepted_ingress)))
        self._accepted_ingress[key] = self.clock(), result

    async def acknowledge_batch(
        self, account: str, events: list[Inbound], results: list[dict[str, Any]]
    ) -> None:
        """Consume outcomes only after the delivery advances its offset or answers 2xx."""
        for event, result in zip(events, results, strict=True):
            key = account, event.chat, event.id
            cached = self._accepted_ingress.get(key)
            if cached is not None and cached[1] is result:
                self._accepted_ingress.pop(key)

    async def submit(self, account: str, event: Inbound, *, wait: bool = True) -> dict[str, Any]:
        return (await self.submit_batch(account, [event], wait=wait))[0]

    async def _wait_ingress(
        self, tasks: dict[tuple[str, str, str], asyncio.Task[dict[str, Any]]]
    ) -> set[asyncio.Task[dict[str, Any]]]:
        """Observe all siblings together; never cancel their acceptance transactions."""
        loop = asyncio.get_running_loop()
        short_deadline = loop.time() + self.settings.channel_lookup_timeout
        while pending := {key: task for key, task in tasks.items() if not task.done()}:
            progress = [self._ingress_progress[key] for key in pending]
            for item in progress:
                item.changed.clear()
            now = loop.time()
            deadline = short_deadline
            if now >= short_deadline:
                if any(
                    not item.answered
                    or item.phase not in {"lookup", "resolving", "declining"}
                    or now >= item.deadline
                    for item in progress
                ):
                    return set(pending.values())
                deadline = min(item.deadline for item in progress)
            changes = [asyncio.create_task(item.changed.wait()) for item in progress]
            try:
                await asyncio.wait(
                    [*pending.values(), *changes],
                    timeout=max(0.0, deadline - now),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for change in changes:
                    change.cancel()
                await asyncio.gather(*changes, return_exceptions=True)
        return set()

    async def submit_batch(
        self, account: str, events: list[Inbound], *, wait: bool = True, acknowledge: bool = True
    ) -> list[dict[str, Any]]:
        """One delivery, one deadline, one acknowledgement decision for every event.

        HTTP callers keep outcomes until their response is sent. On failure/cancellation
        every unfinished attempt is deferred, and completed outcomes remain available for
        a redelivery. This process-local cache is one-use, capped at 128 entries / 300 s;
        expiry, eviction and restart permit fresh processing.
        """
        if self._closing:
            raise NotebookUnavailableError("Channel runtime is closing")
        self._accepted_ingress = {
            k: value for k, value in self._accepted_ingress.items() if self.clock() - value[0] < 300
        }
        keys = [(account, event.chat, event.id) for event in events]
        new_keys = set(keys) - self._ingress.keys() - self._accepted_ingress.keys()
        if len(self._ingress) + len(new_keys) > 128:
            self._ingress_deferred.update(key for key in keys if key in self._ingress)
            raise NotebookUnavailableError("Channel acceptance is busy")
        tasks: dict[tuple[str, str, str], asyncio.Task[dict[str, Any]]] = {}
        outcomes = {
            key: self._accepted_ingress[key][1] for key in keys if key in self._accepted_ingress
        }

        def start(event: Inbound, key: tuple[str, str, str]) -> asyncio.Task[dict[str, Any]]:
            self._ingress_progress[key] = _IngressProgress()

            async def attempt() -> dict[str, Any]:
                token = self._retry_ingress.set(key)
                try:
                    return await self.receive(account, event)
                except NotebookUnavailableError as exc:
                    self._notice_pending(
                        account, event, exc.language or self._fallback_language(account, event)
                    )
                    raise
                finally:
                    self._retry_ingress.reset(token)

            task = asyncio.create_task(attempt())
            self._ingress[key] = task

            def finished(done: asyncio.Task[dict[str, Any]]) -> None:
                self._ingress.pop(key, None)
                self._ingress_progress.pop(key, None)
                self._ingress_deferred.discard(key)
                self._ingress_replying.discard(key)
                # Always retain the outcome until the enclosing delivery acknowledges it.
                # Retrieve exceptions even when all HTTP callers have gone away.
                if not done.cancelled() and done.exception() is None:
                    self._remember_outcome(key, done.result())

            task.add_done_callback(finished)
            return task

        for event, key in zip(events, keys, strict=True):
            if key not in outcomes and key not in tasks:
                tasks[key] = self._ingress.get(key) or start(event, key)
        try:
            if tasks:
                if wait:
                    _, pending = await asyncio.wait(
                        tasks.values(), timeout=self.settings.channel_lookup_timeout
                    )
                else:
                    pending = await self._wait_ingress(tasks)
                for event, key in zip(events, keys, strict=True):
                    if tasks.get(key) in pending:
                        cached = self._routes.get((account, event.chat))
                        language = (
                            cached[2].language
                            if cached
                            else self._fallback_language(account, event)
                        )
                        self._notice_pending(account, event, language)
                if pending and not wait:
                    raise NotebookUnavailableError("Notebook acceptance is pending")
                # Shield individually: cancellation of the caller cannot cancel a commit.
                for key, task in tasks.items():
                    outcomes[key] = await asyncio.shield(task)
            results = [outcomes[key] for key in keys]
        except BaseException:
            for key, task in tasks.items():
                if not task.done():
                    self._ingress_deferred.add(key)
                elif not task.cancelled() and task.exception() is None:
                    self._remember_outcome(key, task.result())
            for key, result in outcomes.items():
                self._remember_outcome(key, result)
            raise
        if acknowledge:
            await self.acknowledge_batch(account, events, results)
        return results

    async def control(
        self,
        slug: str,
        target: Binding,
        event: Inbound,
        cmd: str,
        *,
        expected_selected_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Receipt check, cancellation/reset, and acknowledgement are atomic."""
        async with self._accepting(slug, target.account, event, check_binding_first=True) as conn:
            await ingestion.lock_notebook(conn)
            target = await store.lock_binding(conn, target.id)
            if expected_selected_at is not None and target.selected_at != expected_selected_at:
                raise store.BindingUnavailable("Channel selection changed during receipt lookup")
            text = say(cmd, target.language)
            old = await store.receipt(conn, target.account, event)
            if old:
                return {"notebook": slug, **old}
            receipt = await store.accept(conn, target, event, {"parts": [text]})
            await store.stop(conn, target)
            if cmd == "new":
                thread = await chat.create_thread(conn)
                target = await store.patch(conn, target.id, thread_id=thread.id)
            await self.queue_text(conn, target, event, receipt["id"], text)
        self._update_cached_binding(target.account, event.chat, slug, target)
        return {"notebook": slug, **receipt}

    def _remember_unknown(self, key: tuple[str, str, str], slug: str) -> None:
        self._mark_unreachable(slug)
        self._routes.pop((key[0], key[1]), None)
        if key not in self._unknown_ingress:
            if len(self._unknown_ingress) >= 128:
                self._unknown_ingress.pop(next(iter(self._unknown_ingress)))
            self._unknown_ingress[key] = self.clock(), slug

    async def receive(self, account: str, event: Inbound) -> dict[str, Any]:
        if (
            self.account(account).channel == "line"
            and event.timestamp is not None
            and time.time() - event.timestamp > 3600
        ):
            return {"state": "ignored"}
        self._unknown_ingress = {
            k: v for k, v in self._unknown_ingress.items() if self.clock() - v[0] < 300
        }
        key = account, event.chat, event.id
        unknown = self._unknown_ingress.get(key)
        if unknown is not None:
            slug = unknown[1]
            try:
                if not await self._can_reach(slug):
                    return await self._reply_unconfirmed(account, event)
                async with self.ingress_connection(slug) as conn:
                    receipt = await store.receipt(conn, account, event)
            except NotebookUnavailableError:
                raise
            except Exception:
                self._mark_unreachable(slug)
                return await self._reply_unconfirmed(account, event)
            self._unknown_ingress.pop(key, None)
            self._unreachable.pop(slug, None)
            self._unavailable_chats.pop((account, event.chat), None)
            if receipt:
                return {"notebook": slug, **receipt}
        try:
            return await self._receive(account, event)
        except _AcceptanceUnknown as exc:
            self._remember_unknown(key, exc.slug)
            return await self._reply_unconfirmed(account, event)

    async def _receive(self, account: str, event: Inbound) -> dict[str, Any]:
        adapter = self.adapter(account)
        if event.callback_query_id and isinstance(adapter, Telegram):
            with suppress(DeliveryError):
                await adapter.answer_callback(event.callback_query_id)
        if event.group and not event.addressed:
            return {"state": "ignored"}
        cmd, arg = command(event.text)
        key = (account, event.chat)
        retry = (
            self._retry_ingress.get() is not None
            and (account, event.chat, event.id) in self._ingress_notices
        )
        if (
            cmd in {"pair", "use"}
            and not retry
            and not self._allow_command_scan(account, event.chat)
        ):
            language = self._fallback_language(account, event)
            if not await self._has_reachable_notebook():
                raise NotebookUnavailableError("No notebook databases are reachable", language)
            text = (
                say("command_busy", language)
                if language
                else say("command_busy", "zh-Hant") + "\n" + say("command_busy", "en")
            )
            parts = await self._send_reply(
                account, event, text, key=f"throttled:{event.id}", language=language
            )
            return {"state": "throttled", "response": {"parts": parts}}

        last_unknown = self.unknown.get(key)
        skip_bindings = (
            cmd not in {"pair", "use"}
            and last_unknown is not None
            and self.clock() - last_unknown <= 60
        )

        async def find_receipt(slug: str) -> tuple[str, dict[str, Any] | None, list[Binding]]:
            key = slug, account, event.chat
            async with self.registry.connection(slug) as conn:
                old = await store.bound_receipt(conn, account, event)
                cleanup = key in self._pending_deselections
                bound = (
                    await self._read_peer_bindings(conn, *key)
                    if cleanup or not (old or skip_bindings)
                    else []
                )
            bound = await self._ready_peer_bindings(
                slug, account, event.chat, bound, require_ready=old is not None
            )
            return slug, old, bound

        lookups: set[asyncio.Task[Lookup]] = set()
        pending = lookups.copy()
        task_slugs: dict[asyncio.Task[Lookup], str] = {}
        answered: dict[str, list[Binding]] = {}
        safe_route: tuple[str, Binding] | None = None
        choices: list[tuple[datetime, str, Binding]] = []
        failed = False
        shortcut_deadline: float | None = None

        def remember(slug: str, bound: list[Binding]) -> None:
            answered[slug] = bound
            if progress := self._progress():
                progress.answered = True
                progress.changed.set()
            self._unreachable.pop(slug, None)
            cached = self.registry._readiness.get(slug)
            if cached and cached[1].state == "unreachable":
                self.registry.invalidate(slug)

        try:
            if progress := self._progress():
                # One original lookup budget plus one bounded completion allowance.
                # This value belongs to the attempt, so redelivery never resets it.
                progress.deadline = (
                    asyncio.get_running_loop().time()
                    + self.settings.channel_database_timeout
                    + self.settings.channel_lookup_timeout
                )
            async with asyncio.timeout(self.settings.channel_database_timeout):
                lookup_deadline = (
                    asyncio.get_running_loop().time() + self.settings.channel_lookup_timeout
                )
                task_slugs = {
                    asyncio.create_task(find_receipt(slug)): slug
                    for slug in await self.registry.entries()
                }
                lookups = set(task_slugs)
                pending = lookups.copy()
                while pending:
                    wait_for = shortcut_deadline
                    if cmd in {"pair", "use"}:
                        # These commands are decided where they land, so a silent
                        # notebook is not waited out past the lookup timeout.
                        wait_for = (
                            lookup_deadline if wait_for is None else min(wait_for, lookup_deadline)
                        )
                    wait = (
                        max(0.0, wait_for - asyncio.get_running_loop().time())
                        if wait_for is not None
                        else None
                    )
                    done, pending = await asyncio.wait(
                        pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED
                    )
                    if not done:
                        if cmd not in {"pair", "use"}:
                            _, slug, target = max(choices, key=lambda item: (item[0], item[2].id))
                            safe_route = slug, target
                        break
                    found: list[Lookup] = []
                    for task in done:
                        try:
                            found.append(task.result())
                        except Exception:
                            failed = True
                    for slug, old, bound in found:
                        remember(slug, bound)
                        if old:
                            return {"notebook": slug, **old}
                    choices.extend(
                        (binding.selected_at, slug, binding)
                        for slug, _, bound in found
                        for binding in bound
                        if binding.is_selected
                    )
                    if cmd not in {"pair", "use"} and choices and (failed or pending):
                        _, slug, target = max(choices, key=lambda item: (item[0], item[2].id))
                        # Selecting or rebinding resets this timestamp, even for an old binding.
                        later_than_selection = event.timestamp is not None and event.timestamp > (
                            target.selected_at.timestamp() + SELECTION_EVENT_MARGIN.total_seconds()
                        )
                        if (
                            target.selected_at < datetime.now(UTC) - timedelta(hours=24)
                            or later_than_selection
                        ):
                            if not pending:
                                safe_route = slug, target
                                break
                            shortcut_deadline = lookup_deadline
                        else:
                            shortcut_deadline = None
        except TimeoutError:
            pass
        finally:
            for task in pending:
                task.cancel()
            if lookups:
                await asyncio.gather(*lookups, return_exceptions=True)

        self._phase("resolving")
        for task in task_slugs:
            slug = task_slugs[task]
            if task.cancelled() or slug in answered:
                continue
            try:
                found_slug, old, bound = task.result()
            except Exception:
                continue
            remember(found_slug, bound)
            if old:
                return {"notebook": found_slug, **old}

        missing = set(task_slugs.values()) - set(answered)
        if not missing and safe_route is None:
            known = {(slug, binding.id) for _, slug, binding in choices}
            for slug, bound in answered.items():
                for binding in bound:
                    if binding.is_selected and (slug, binding.id) not in known:
                        choices.append((binding.selected_at, slug, binding))
        if missing and safe_route is None:
            if not answered:
                raise NotebookUnavailableError("Cannot check channel receipts")
            for slug in missing:
                self._mark_unreachable(slug)
            # /pair and /use continue through locate. A receipt in a notebook that
            # answered was returned above; the command looks again where it lands.
            if cmd not in {"pair", "use"}:
                order = list(dict.fromkeys(task_slugs.values()))
                bindings = [binding for slug in order for binding in answered.get(slug, [])]
                selected = [binding for binding in bindings if binding.is_selected]
                if selected:
                    language, available = selected[0].language, None
                elif bindings:
                    language = bindings[0].language
                    available = [slug for slug in order if answered.get(slug)]
                else:
                    language, available = self._fallback_language(account, event), None
                return await self._reply_unavailable(
                    account, event, language, available=available, no_write=True
                )

        previous = await self._resolve_cached_route(account, event.chat)
        scanned_route: tuple[str, Binding] | None = None
        if choices:
            _, slug, target = max(choices, key=lambda item: (item[0], item[2].id))
            scanned_route = slug, target
            if len(choices) > 1:
                await self.propagate_selection(slug, target)
            self._unavailable_chats.pop(key, None)
            for k in [k for k in self._bindings if k[1] == account and k[2] == event.chat]:
                self._bindings.pop(k, None)
            if (
                previous is None
                or previous[0] != slug
                or previous[1].id != target.id
                or previous[1].selected_at != target.selected_at
            ):
                self._cache_route(account, event.chat, slug, target)
            else:
                self._update_cached_binding(account, event.chat, slug, target)
        elif not skip_bindings:
            self._evict_chat_cache(account, event.chat)

        # Every notebook answered and none holds a binding. Readiness must not choose the reply.
        if (
            cmd not in {"pair", "use"}
            and not skip_bindings
            and not missing
            and answered
            and safe_route is None
            and not any(answered.values())
        ):
            return await self._reply_unpaired(account, event)

        if cmd not in {"pair", "use"}:
            cached_route = safe_route or scanned_route
            if cached_route is not None:
                slug, target = cached_route
                try:
                    if safe_route is not None:
                        self._unreachable.pop(slug, None)
                    if not await self._can_reach(slug):
                        self._routes.pop(key, None)
                        if safe_route is not None:
                            raise NotebookUnavailableError("Cannot check channel receipts")
                    else:
                        if cmd in {"stop", "new"}:
                            return await self.control(
                                slug,
                                target,
                                event,
                                cmd,
                                expected_selected_at=target.selected_at if safe_route else None,
                            )
                        async with self._accepting(
                            slug, account, event, check_binding_first=True
                        ) as conn:
                            if safe_route is not None:
                                current = await store.lock_binding(conn, target.id)
                                if current.selected_at != target.selected_at:
                                    raise store.BindingUnavailable(
                                        "Channel selection changed during receipt lookup"
                                    )
                            receipt = await store.accept(conn, target, event)
                        return {"notebook": slug, **receipt}
                except _AcceptanceUnknown:
                    raise
                except KeyError as exc:
                    self._evict_chat_cache(account, event.chat)
                    if safe_route is not None:
                        raise NotebookUnavailableError(
                            "Channel selection changed during receipt lookup"
                        ) from exc
                except NotebookUnavailableError:
                    raise
                except Exception as exc:
                    self._mark_unreachable(slug)
                    self._routes.pop(key, None)
                    if safe_route is not None:
                        raise NotebookUnavailableError("Cannot check channel receipts") from exc
            else:
                last_unknown = self.unknown.get(key)
                if last_unknown is not None and self.clock() - last_unknown <= 60:
                    return await self._reply_unpaired(account, event)

        cached_unavailable = self._unavailable_chats.get(key)
        if (
            cmd not in {"pair", "use"}
            and cached_unavailable
            and self.clock() - cached_unavailable[0] < 10
        ):
            locations = [
                Location(loc.slug, [], "unknown") if self._known_unreachable(loc.slug) else loc
                for loc in cached_unavailable[1]
            ]
        else:
            locations = await self.locate(account, event)
        unknown_slugs = [loc.slug for loc in locations if loc.status == "unknown"]
        if locations and len(unknown_slugs) == len(locations):
            raise NotebookUnavailableError("No notebook databases are reachable")

        if cmd == "pair":
            for location in locations:
                if location.status == "unknown":
                    continue
                try:
                    target = None
                    receipt: dict[str, Any] = {}
                    # A code absent here cannot write anything. A positive hint still
                    # goes through redeem's locked validation in the transaction below.
                    async with self.ingress_connection(location.slug) as conn:
                        if not await store.pairing_available(conn, arg, account):
                            continue
                    async with self._accepting(location.slug, account, event) as conn:
                        old = await store.receipt(conn, account, event)
                        if old:
                            return {"notebook": location.slug, **old}
                        target = await store.redeem(
                            conn, arg, account, self.account(account).channel, event
                        )
                        if target:
                            text = say("paired", event.language, slug=location.slug)
                            safe_event = event.model_copy(update={"text": "/pair"})
                            receipt = await store.accept(
                                conn, target, safe_event, {"parts": [text]}
                            )
                            await self.queue_text(conn, target, safe_event, receipt["id"], text)
                except _AcceptanceUnknown:
                    raise
                except Exception:
                    self._mark_unreachable(location.slug)
                    if location.slug not in unknown_slugs:
                        unknown_slugs.append(location.slug)
                    continue
                if target:
                    # The receipt committed; selection propagation cannot undo acceptance.
                    with suppress(Exception):
                        await self.propagate_selection(location.slug, target)
                    return {"notebook": location.slug, **receipt}
                # A concurrent redemption can invalidate the positive hint. Only a
                # successfully completed no-target transaction proves no write here.
                self._phase("resolving")
            # A concurrent replay may have consumed the code while this request waited.
            for location in locations:
                if location.status == "unknown" or location.slug in unknown_slugs:
                    continue
                try:
                    async with self.ingress_connection(location.slug) as conn:
                        old = await store.receipt(conn, account, event)
                    if old:
                        return {"notebook": location.slug, **old}
                except Exception:
                    self._mark_unreachable(location.slug)
                    if location.slug not in unknown_slugs:
                        unknown_slugs.append(location.slug)
            if locations and len(unknown_slugs) == len(locations):
                raise NotebookUnavailableError("No notebook databases are reachable")
            if unknown_slugs:
                if self._deferred_to_platform() and not self._proven_no_write(account, event):
                    raise NotebookUnavailableError(
                        "Pairing notebook is unavailable", event.language
                    )
                if not await self._has_reachable_notebook():
                    raise NotebookUnavailableError("No notebook databases are reachable")
                language = self._fallback_language(account, event)
                text = (
                    say("pair_unavailable", language)
                    if language
                    else say("pair_unavailable", "zh-Hant") + "\n" + say("pair_unavailable", "en")
                )
                parts = await self._send_reply(
                    account,
                    event,
                    text,
                    key=f"pair_unavailable:{event.id}",
                    language=language,
                    no_write=True,
                )
                return {"state": "unavailable", "response": {"parts": parts}}
            return await self._reply_unpaired(
                account, event, "invalid_pair", unbound=not any(loc.bindings for loc in locations)
            )

        all_choices = sorted(
            ((b.selected_at, loc.slug, b) for loc in locations for b in loc.bindings),
            key=lambda item: (item[0], item[2].id),
            reverse=True,
        )
        selected_choices = [item for item in all_choices if item[2].deselected_at is None]

        if cmd == "use" and all_choices:
            for _, peer, _ in all_choices:
                try:
                    async with self.ingress_connection(peer) as conn:
                        old = await store.receipt(conn, account, event)
                    if old:
                        return {"notebook": peer, **old}
                except Exception:
                    self._mark_unreachable(peer)
            fallback_slug, fallback_target = (
                (selected_choices[0][1], selected_choices[0][2])
                if selected_choices
                else (all_choices[0][1], all_choices[0][2])
            )
            if arg in unknown_slugs:
                return await self._reply_unavailable(
                    account,
                    event,
                    fallback_target.language,
                    available=[s for _, s, _ in all_choices],
                    no_write=True,
                )
            match = next(((s, b) for _, s, b in all_choices if s == arg), None)
            if match is None:
                if selected_choices:
                    return await self.immediate(
                        fallback_slug, fallback_target, event, say("pair", fallback_target.language)
                    )
                return await self._reply_unavailable(
                    account,
                    event,
                    fallback_target.language,
                    available=[s for _, s, _ in all_choices],
                    no_write=True,
                )
            for _, other_slug, other in all_choices:
                try:
                    async with self.ingress_connection(other_slug) as conn:
                        busy = await store.pending(conn, other.id)
                except Exception:
                    self._mark_unreachable(other_slug)
                    busy = False
                if busy:
                    return await self.immediate(
                        other_slug,
                        other,
                        event,
                        say("busy", other.language),
                        # An outstanding job still belongs to its original binding
                        # after a switch. Refusing /use does not select it again.
                        require_selected=False,
                    )
            slug, target = match
            try:
                async with self._accepting(slug, account, event) as conn:
                    await store.lock_binding(conn, target.id, selected=False)
                    old = await store.receipt(conn, account, event)
                    if old:
                        return {"notebook": slug, **old}
                    target = await store.select(conn, target.id)
                    text = say("use", target.language, slug=slug)
                    receipt = await store.accept(conn, target, event, {"parts": [text]})
                    await self.queue_text(conn, target, event, receipt["id"], text)
            except _AcceptanceUnknown:
                raise
            except Exception:
                self._mark_unreachable(slug)
                return await self._reply_unavailable(
                    account,
                    event,
                    target.language,
                    slug=slug,
                    available=[s for _, s, _ in all_choices if s != slug],
                )
            with suppress(Exception):
                await self.propagate_selection(slug, target)
            return {"notebook": slug, **receipt}

        if not selected_choices:
            if all_choices or unknown_slugs:
                if len(self._unavailable_chats) >= 10000 and key not in self._unavailable_chats:
                    oldest = min(
                        self._unavailable_chats, key=lambda k: self._unavailable_chats[k][0]
                    )
                    self._unavailable_chats.pop(oldest)
                if cached_unavailable is None or self.clock() - cached_unavailable[0] >= 10:
                    self._unavailable_chats[key] = (self.clock(), locations)
                language = (
                    all_choices[0][2].language
                    if all_choices
                    else self._fallback_language(account, event)
                )
                return await self._reply_unavailable(
                    account,
                    event,
                    language,
                    available=[s for _, s, _ in all_choices],
                    no_write=True,
                )
            return await self._reply_unpaired(account, event)

        _, slug, target = selected_choices[0]
        if len(selected_choices) > 1:
            await self.propagate_selection(slug, target)
        else:
            self._cache_route(account, event.chat, slug, target)

        try:
            if cmd in {"stop", "new"}:
                return await self.control(slug, target, event, cmd)
            async with self._accepting(slug, account, event, check_binding_first=True) as conn:
                receipt = await store.accept(conn, target, event)
        except _AcceptanceUnknown:
            raise
        except KeyError:
            self._evict_chat_cache(account, event.chat)
            return await self._reply_unpaired(account, event, unbound=False)
        except Exception:
            self._mark_unreachable(slug)
            self._routes.pop(key, None)
            return await self._reply_unavailable(
                account,
                event,
                target.language,
                slug=slug,
                available=[s for _, s, _ in all_choices if s != slug],
            )
        return {"notebook": slug, **receipt}

    async def process(self, ctx: JobContext, identity: str) -> dict[str, Any]:
        try:
            return await self._process(ctx, identity)
        except jobs.LeaseLost:
            raise
        except Exception as exc:
            logger.exception("Channel inbound %s failed at processing boundary", identity)
            if (
                isinstance(exc, (oracledb.Error, TimeoutError, ConnectionError))
                and ctx.job.attempts < ctx.job.max_attempts
            ):
                async with ctx.connection() as conn, transaction(conn):
                    await jobs.fail(
                        conn,
                        ctx.job,
                        public_failure(exc),
                        backoff_seconds=min(60, 2**ctx.job.attempts),
                    )
                raise jobs.LeaseLost(ctx.job.id) from None
            # Decode only stable receipt columns: the persisted event may be malformed.
            async with ctx.connection() as conn, transaction(conn):
                await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
                return await self.fail_inbox(conn, identity)

    async def fail_inbox(self, conn: Connection, identity: str) -> dict[str, Any]:
        record = await store.inbox(conn, identity)
        if record["state"] == "completed":
            return record["response"]
        target = await store.binding(conn, record["binding_id"])
        event = Inbound(id=record["event_id"], chat=record["chat_id"], language=target.language)
        parts = await self.queue_text(
            conn,
            target,
            event,
            identity,
            say("error", target.language),
            preview_id=record["response"].get("preview_id"),
        )
        response = {"parts": parts, "error": "channel_processing_failed"}
        await store.save_response(conn, identity, response, completed=True)
        await store.clear_active_job(conn, target.id, record["job_id"])
        return response

    async def _process(self, ctx: JobContext, identity: str) -> dict[str, Any]:
        async with ctx.connection() as conn, transaction(conn):
            record = await store.inbox(conn, identity)
            if record["state"] == "completed":
                return record["response"]
            target = await store.binding(conn, record["binding_id"])
            if target.revoked_at or not target.deliverable:
                await store.save_response(conn, identity, {"parts": []}, completed=True)
                return {"revoked": bool(target.revoked_at), "undeliverable": not target.deliverable}
            acquired = await store.acquire_chat(conn, target, identity, ctx.job.id)
            if not acquired:
                await jobs.release(conn, ctx.job)
                # Do not spend retries while an older question is still generating.
                await jobs.defer(conn, ctx.job.id, 1)
        if not acquired:
            raise jobs.LeaseLost(ctx.job.id)
        event = Inbound.model_validate(record["event"])
        response = record["response"]
        cmd, arg = command(event.text)
        try:
            if response.get("parts"):
                text = "\n\n".join(response["parts"])
            elif event.attachments or cmd == "note" or re.fullmatch(r"https?://\S+", event.text):
                text = await self.capture(ctx, record, target, event, cmd, arg)
                async with ctx.connection() as conn:
                    response = (await store.inbox(conn, identity))["response"]
            else:
                text = await self.command(ctx, target, event, cmd, arg)
                if text is None:
                    if cmd == "suggest" or event.text.strip() in {"1", "2", "3"}:
                        suggest_inbox_id: str | None = None
                        choice = event.text.strip()
                        if cmd == "suggest":
                            tokens = arg.split()
                            if len(tokens) == 2:
                                suggest_inbox_id, choice = tokens[0], tokens[1]
                            else:
                                choice = arg.strip()
                        async with ctx.connection() as conn:
                            choices = await store.suggestions(
                                conn, target.id, inbox_id=suggest_inbox_id
                            )
                        if not choice.isdigit() or not 1 <= int(choice) <= len(choices):
                            text = say("suggest", target.language)
                        else:
                            event.text = choices[int(choice) - 1]
                    if text is None:
                        text, response = await self.ask(
                            ctx, record, target, event, response.get("source_ids")
                        )
        except DeliveryError as exc:
            logger.warning(
                "Delivery error processing inbound channel message %s (account=%s, chat=%s): %s",
                identity,
                target.account,
                event.chat,
                exc,
                exc_info=True,
            )
            if not exc.permanent and ctx.job.attempts < ctx.job.max_attempts:
                async with ctx.connection() as conn, transaction(conn):
                    await jobs.fail(
                        conn,
                        ctx.job,
                        public_failure(exc),
                        backoff_seconds=max(min(exc.retry_after, 60), min(60, 2**ctx.job.attempts)),
                    )
                raise jobs.LeaseLost(ctx.job.id) from None
            text = say("oversize" if str(exc) == "file_too_large" else "error", target.language)
        except (ModelError, ValueError) as exc:
            logger.warning(
                "Error processing inbound channel message %s (account=%s, chat=%s): %s",
                identity,
                target.account,
                event.chat,
                exc,
                exc_info=True,
            )
            text = say("oversize" if str(exc) == "file_too_large" else "error", target.language)
        except jobs.LeaseLost:
            raise
        except (oracledb.Error, TimeoutError, ConnectionError) as exc:
            logger.warning(
                "Transient error processing inbound channel message %s "
                "(account=%s, chat=%s, attempt=%s/%s): %s",
                identity,
                target.account,
                event.chat,
                ctx.job.attempts,
                ctx.job.max_attempts,
                exc,
                exc_info=True,
            )
            if ctx.job.attempts < ctx.job.max_attempts:
                async with ctx.connection() as conn, transaction(conn):
                    await jobs.fail(
                        conn,
                        ctx.job,
                        public_failure(exc),
                        backoff_seconds=min(60, 2**ctx.job.attempts),
                    )
                raise jobs.LeaseLost(ctx.job.id) from None
            response.pop("partial", None)
            text = say("error", target.language)
        except Exception:
            logger.exception(
                "Unexpected error processing inbound channel message %s (account=%s, chat=%s)",
                identity,
                target.account,
                event.chat,
            )
            response.pop("partial", None)
            text = say("error", target.language)
        async with ctx.connection() as conn, transaction(conn):
            try:
                await store.lock_binding(conn, target.id, selected=False)
            except store.BindingUnavailable:
                await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
                await store.save_response(conn, identity, {"parts": []}, completed=True)
                await store.clear_active_job(conn, target.id, ctx.job.id)
                return {"revoked": True}
            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
            parts = await self.queue_text(
                conn,
                target,
                event,
                identity,
                text,
                suggestions=response.get("suggestions", []),
                preview_id=response.get("preview_id"),
            )
            response.update({"parts": parts})
            await store.save_response(conn, identity, response, completed=True)
            await store.patch(conn, target.id, active_job=None)
        return response

    async def command(
        self, ctx: JobContext, target: Binding, event: Inbound, cmd: str, arg: str
    ) -> str | None:
        language = target.language
        if cmd == "help":
            return say("help", language)
        if cmd == "notebooks":
            locations = await self.locate(target.account, event)
            lines: list[str] = []
            seen_current = False
            unknown = False
            for loc in locations:
                if loc.slug == ctx.slug:
                    seen_current = True
                    lines.append(loc.slug)
                elif loc.bindings:
                    lines.append(loc.slug)
                elif loc.status == "unknown":
                    unknown = True
            if not seen_current:
                lines.insert(0, ctx.slug)
            if unknown:
                lines.append(say("notebook_unavailable", language))
            return "\n".join(lines)
        if cmd == "status":
            role = (
                ("可讀寫" if target.role == "writer" else "唯讀")
                if language == "zh-Hant"
                else target.role
            )
            return say("status", language, slug=ctx.slug, role=role, channel=target.channel)
        if cmd == "language":
            if arg not in {"en", "zh-Hant"}:
                return "/language en | zh-Hant"
            async with ctx.connection() as conn, transaction(conn):
                await store.patch(conn, target.id, language=arg)
            return say("language", arg)
        if cmd == "model":
            if arg:
                name, _ = await self.answers.profiles.resolve(arg)
                async with ctx.connection() as conn, transaction(conn):
                    await store.patch(conn, target.id, model_profile=name)
                return say("model", language, model=name)
            listing = await self.answers.profiles.listing()
            return (
                say("model", language, model=target.model_profile or listing.defaults["chat"])
                + "\n"
                + ", ".join(item.name for item in listing.items if item.available)
            )
        async with ctx.connection() as conn, transaction(conn):
            if cmd == "new":
                thread = await chat.create_thread(conn)
                await store.patch(conn, target.id, thread_id=thread.id)
                return say("new", language)
            if cmd == "sources":
                page = await sources.list_sources(conn, limit=20)
                titles = "\n".join(render.escape_markdown(s.title or s.id) for s in page.items)
                return titles or say("empty_sources", language)
            if cmd == "digest":
                digest = await store.latest_digest(conn)
                return render.notice(digest) if digest else say("no_digest", language)
            if cmd == "unbind":
                await store.unbind(conn, target.id)
                await audit.append(
                    conn,
                    f"channel:{target.account}:{event.user or event.chat}",
                    "channel.unbind",
                    target_kind="channel_binding",
                    target_id=target.id,
                    detail={
                        "user": event.user or event.chat,
                        "account": target.account,
                        "chat_id": event.chat,
                    },
                )
                self._evict_chat_cache(target.account, event.chat)
                return say("unbound", language, slug=ctx.slug)
        return say("help", language) if cmd and cmd != "suggest" else None

    async def capture(
        self,
        ctx: JobContext,
        record: dict[str, Any],
        target: Binding,
        event: Inbound,
        cmd: str,
        arg: str,
    ) -> str:
        if target.role != "writer":
            return say("writer", target.language)
        adapter = self.adapter(target.account)
        # Download completely before acquiring a database connection.
        documents: list[tuple[SourceCreate, bytes | None]] = []
        actor = f"channel:{target.account}:{event.chat}"
        total_bytes = 0
        for item in event.attachments:
            data = await adapter.download(item)
            total_bytes += len(data)
            if total_bytes > adapter.capabilities.max_file_bytes:
                raise DeliveryError("file_too_large", permanent=True)
            documents.append(
                (
                    SourceCreate(
                        kind="file",
                        title=item.filename,
                        media_type=item.media_type,
                        created_by=actor,
                        metadata={
                            "filename": item.filename,
                            "channel_account": target.account,
                            "channel_original_capture": True,
                        },
                    ),
                    data,
                )
            )
        if not documents:
            if cmd == "note":
                if not arg:
                    return say("help", target.language)
                documents.append(
                    (
                        SourceCreate(
                            kind="note",
                            title=arg[:100],
                            media_type="text/markdown",
                            created_by=actor,
                        ),
                        arg.encode(),
                    )
                )
            else:
                documents.append(
                    (SourceCreate(kind="url", origin_uri=event.text, created_by=actor), None)
                )
        ids = []
        async with ctx.connection() as conn, transaction(conn):
            await ingestion.lock_notebook(conn)
            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
            try:
                current = await store.lock_binding(conn, target.id, selected=False)
            except store.BindingUnavailable:
                return say("writer", target.language)
            if current.role != "writer":
                return say("writer", target.language)
            for value, data in documents:
                result = await ingest.create(conn, value, data)
                ids.append(result["source"]["id"])
            text = say("captured", target.language, count=len(ids))
            await store.save_response(conn, record["id"], {"parts": [text], "source_ids": ids})
            await jobs.enqueue(
                conn,
                "channel.source_ready",
                {
                    "binding_id": target.id,
                    "source_ids": ids,
                    "inbox_id": record["id"],
                    "caption": event.text if event.attachments else "",
                },
                max_attempts=30,
                dedupe_key=f"channel.source_ready:{record['id']}",
            )
        return text

    async def ask(
        self,
        ctx: JobContext,
        record: dict[str, Any],
        target: Binding,
        event: Inbound,
        source_ids: list[str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        adapter = self.adapter(target.account)
        response = record["response"]
        recovering = False
        async with ctx.connection() as conn, transaction(conn):
            if not target.thread_id:
                thread = await chat.create_thread(conn)
                target = await store.patch(conn, target.id, thread_id=thread.id)
            assert target.thread_id is not None
            await chat.recover_interrupted(
                conn, thread_id=target.thread_id, max_age_seconds=self.answers.lifetime_seconds
            )
            if not response.get("message_id") and "exchange_started_after" in response:
                found = await store.exchange_assistant_id(
                    conn, target.thread_id, response["exchange_started_after"]
                )
                if found:
                    response["message_id"] = found
                    await store.save_response(conn, record["id"], response)
            if response.get("message_id"):
                previous = await chat.get_message(conn, response["message_id"])
                if previous.status == "completed":
                    response["provenance"] = "derived"
                    response.pop("partial", None)
                    response["suggestions"] = previous.suggestions[:3]
                    return render.answer(
                        previous, ctx.slug, target.language, self.settings.public_url
                    ), response
                if previous.status == "streaming":
                    await jobs.release(conn, ctx.job)
                    await jobs.defer(conn, ctx.job.id, 1, "answer_recovering")
                    recovering = True
                else:
                    partial = response.pop("partial", "")
                    if (
                        previous.status == "cancelled"
                        or (previous.error or {}).get("code") == "interrupted"
                    ):
                        prev_markers = {c.marker for c in previous.citations}
                        written = render.normalize_markdown(
                            previous.content or partial, citation_markers=prev_markers
                        ).strip()
                        notice = say("interrupted", target.language)
                        return (f"{written}\n\n{notice}" if written else notice), response
                    return say("error", target.language), response
            if not recovering:
                response["exchange_started_after"] = await store.latest_message_id(
                    conn, target.thread_id
                )
                await store.save_response(conn, record["id"], response)
        if recovering:
            raise jobs.LeaseLost(ctx.job.id)
        assert target.thread_id is not None
        prepared = await self.answers.prepare(
            ctx.slug,
            target.thread_id,
            MessageRequest(content=event.text, model=target.model_profile, source_ids=source_ids),
        )
        if not await ctx.cancelled() and await self.binding_live(ctx.slug, target.id):
            with suppress(DeliveryError):
                await adapter.typing(event)
        preview = response.get("preview_id")
        if (
            adapter.capabilities.edits
            and not preview
            and not await ctx.cancelled()
            and await self.binding_live(ctx.slug, target.id)
        ):
            with suppress(DeliveryError):
                preview = await adapter.send(
                    event,
                    say("thinking", target.language),
                    suggestions=[],
                    key=f"preview:{record['id']}",
                )
                response["preview_id"] = preview
                async with ctx.connection() as conn, transaction(conn):
                    await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
                    await store.save_response(conn, record["id"], response)
        text, last_update, preview_ready_at = "", 0.0, 0.0
        last_stage = ""
        assistant = None
        completed_ready = asyncio.Event()
        pending_preview_body: str | None = None
        preview_task: asyncio.Task[None] | None = None

        async def _edit_preview(body: str) -> None:
            nonlocal preview_ready_at
            if not preview:
                return
            if await ctx.cancelled() or not await self.binding_live(ctx.slug, target.id):
                return
            try:
                await adapter.edit(event, preview, body)
                preview_ready_at = time.monotonic() + adapter.capabilities.edit_interval
            except DeliveryError as exc:
                wait = (
                    exc.retry_after if exc.retry_after > 0 else adapter.capabilities.edit_interval
                )
                preview_ready_at = time.monotonic() + wait

        async def _drain_preview() -> None:
            nonlocal pending_preview_body
            while pending_preview_body is not None:
                body = pending_preview_body
                pending_preview_body = None
                await _edit_preview(body)
                if completed_ready.is_set():
                    break

        async def _schedule_preview(body: str) -> None:
            nonlocal pending_preview_body, preview_task
            pending_preview_body = body
            if preview_task is None or preview_task.done():
                preview_task = asyncio.create_task(_drain_preview())
                await asyncio.sleep(0)

        async def consume() -> None:
            nonlocal text, last_update, last_stage, assistant
            async with StreamPump(self.answers.events(prepared)) as events:
                async for item in events:
                    if item.name == "message.started":
                        response["message_id"] = item.data["assistant_message"]["id"]
                        async with ctx.connection() as conn, transaction(conn):
                            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
                            await store.save_response(conn, record["id"], response)
                    elif item.name == "progress" and not text and preview:
                        raw_stage = item.data.get("stage")
                        stage_key = (
                            "searching"
                            if raw_stage in {"planning", "searching"}
                            else ("writing" if raw_stage == "writing" else "")
                        )
                        if (
                            stage_key
                            and stage_key != last_stage
                            and time.monotonic() >= preview_ready_at
                            and (preview_task is None or preview_task.done())
                        ):
                            last_stage = stage_key
                            await _schedule_preview(say(stage_key, target.language))
                    elif item.name == "delta":
                        text += item.data["text"]
                        if not text.strip():
                            continue
                        now_mono = time.monotonic()
                        should_edit = bool(
                            preview
                            and (preview_task is None or preview_task.done())
                            and now_mono >= preview_ready_at
                            and now_mono - last_update > adapter.capabilities.edit_interval
                        )
                        if "partial" not in response or should_edit:
                            response["partial"] = text
                            async with ctx.connection() as conn, transaction(conn):
                                await jobs.heartbeat(
                                    conn, ctx.job, ctx.registry.settings.lease_seconds
                                )
                                await store.save_response(conn, record["id"], response)
                            if should_edit:
                                preview_parts = render.split(
                                    render.normalize_markdown(text, citation_markers=frozenset()),
                                    adapter.capabilities,
                                )
                                if preview_parts and preview_parts[0].strip():
                                    last_update = now_mono
                                    await _schedule_preview(preview_parts[0])
                    elif item.name == "message.completed":
                        assistant = Message.model_validate(item.data["message"])
                        completed_ready.set()

        task = asyncio.create_task(consume())
        ready_task = asyncio.create_task(completed_ready.wait())
        try:
            while not task.done() and not completed_ready.is_set():
                await asyncio.wait(
                    {task, ready_task}, timeout=0.05, return_when=asyncio.FIRST_COMPLETED
                )
                if not completed_ready.is_set() and await ctx.cancelled():
                    task.cancel()
                    raise jobs.LeaseLost(ctx.job.id)
            if task.done():
                await task
        finally:
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)
            if preview_task is not None:
                if not preview_task.done():
                    preview_task.cancel()
                await protected(asyncio.gather(preview_task, return_exceptions=True))
            if completed_ready.is_set() and not task.done():
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            else:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        response.pop("partial", None)
        if assistant is None:
            return say("error", target.language), response
        response["provenance"] = "derived"
        response["suggestions"] = assistant.suggestions[:3]
        return render.answer(
            assistant, ctx.slug, target.language, self.settings.public_url
        ), response


def runtime(registry: DatabaseRegistry) -> Runtime:
    value = getattr(registry, "_channels_runtime", None)
    if value is None:
        value = Runtime(registry)
        vars(registry)["_channels_runtime"] = value
        original_close = registry.close

        async def _close() -> None:
            try:
                await value.close()
            finally:
                await original_close()

        vars(registry)["close"] = _close
    return value
