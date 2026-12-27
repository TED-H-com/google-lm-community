"""Gateway callbacks use the same platform clock as HTTP Discord events."""

# ruff: noqa: F811
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from channels_support import Platforms
from conftest import Sandbox
from test_channels import (  # noqa: F401
    _create_extra_notebooks,
    _drop_extra_users,
    channel_env,
    notebook_outage,
)

from glm.channels.adapters.discord import Discord
from glm.channels.runner import discord_gateway
from glm.channels.service import runtime
from glm.channels.types import Inbound
from glm.db.sql import execute, one, transaction
from glm.store import channels as store


@pytest.mark.parametrize("silent", [False, True])
@pytest.mark.parametrize("margin", [9, 11])
async def test_gateway_slash_time_controls_partial_outage_shortcut(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, silent: bool, margin: int
) -> None:
    users = await _create_extra_notebooks(db, monkeypatch, ("other",))
    service = runtime(db.registry)
    service.settings.channel_lookup_timeout = 0.3
    service.settings.channel_database_timeout = 1.0
    selected_at = datetime.now(UTC) - timedelta(hours=1)
    snowflake = (int((selected_at.timestamp() + margin) * 1000) - 1420070400000) << 22
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "discord", "discord", "123", role="writer")
        await execute(
            conn,
            "update channel_bindings set selected_at=:stamp where id=:id",
            {"stamp": selected_at, "id": target.id},
        )
    commands: dict[str, Any] = {}
    followups: list[tuple[str, bool]] = []
    deferred: list[bool] = []
    stop = asyncio.Event()

    class Tree:
        def __init__(self, client: Any) -> None:
            pass

        def add_command(self, command: Any) -> None:
            commands[command.name] = command.callback

        async def sync(self) -> None:
            pass

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.user = SimpleNamespace(id=999)
            self.handlers: dict[str, Any] = {}

        def event(self, fn: Any) -> Any:
            self.handlers[fn.__name__] = fn
            return fn

        async def start(self, token: str) -> None:
            await self.handlers["on_ready"]()

            async def defer(*, ephemeral: bool) -> None:
                deferred.append(ephemeral)

            async def send(text: str, *, ephemeral: bool) -> None:
                followups.append((text, ephemeral))

            interaction = SimpleNamespace(
                id=snowflake,
                channel_id=123,
                user=SimpleNamespace(id=42),
                guild_id=None,
                locale="en-US",
                response=SimpleNamespace(defer=defer),
                followup=SimpleNamespace(send=send),
            )
            await commands["status"](interaction)
            await commands["status"](interaction)
            # The ordinary gateway path must use the same clock and routing rule.
            message = SimpleNamespace(
                id=snowflake + 1,
                channel=SimpleNamespace(id=123),
                guild=None,
                content="/status",
                author=SimpleNamespace(id=42, bot=False),
                mentions=[],
                reference=None,
                attachments=[],
            )
            await self.handlers["on_message"](message)
            stop.set()

        async def close(self) -> None:
            pass

    fake = ModuleType("discord")
    fake.Intents = SimpleNamespace(default=lambda: SimpleNamespace(message_content=False))  # type: ignore[attr-defined]
    fake.Client = Client  # type: ignore[attr-defined]
    fake.Interaction = SimpleNamespace  # type: ignore[attr-defined]
    fake.Message = SimpleNamespace  # type: ignore[attr-defined]
    fake.app_commands = SimpleNamespace(CommandTree=Tree, Command=SimpleNamespace)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord", fake)
    adapter = service.adapter("discord")
    assert isinstance(adapter, Discord)
    try:
        async with notebook_outage(db, "other", silent=silent):
            await discord_gateway(service, "discord", adapter, stop)
        async with db.connection() as conn:
            slash = await store.receipt(conn, "discord", Inbound(id=str(snowflake), chat="123"))
            message = await store.receipt(
                conn, "discord", Inbound(id=str(snowflake + 1), chat="123")
            )
            count = await one(conn, "select count(*) n from channel_inbox")
        assert bool(slash) == (margin == 11)
        assert bool(message) == (margin == 11)
        assert count and count["n"] == (2 if margin == 11 else 0)
        assert deferred == [True, True]
        assert followups and all(ephemeral for _, ephemeral in followups)
        if margin == 9:
            assert all("not available" in text for text, _ in followups)
    finally:
        await service.close()
        await _drop_extra_users(db, users)
