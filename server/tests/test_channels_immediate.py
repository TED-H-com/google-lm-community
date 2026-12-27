"""Immediate replies use the same platform limits as queued channel replies."""

# ruff: noqa: F811
import time
from types import SimpleNamespace
from typing import Any

import pytest
from channels_support import Platforms
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401

from glm.channels import render
from glm.channels.adapters import _http
from glm.channels.adapters.discord import Discord
from glm.channels.runner import discord_gateway
from glm.channels.service import Location, runtime
from glm.channels.types import DeliveryError, Inbound
from glm.db.sql import transaction
from glm.store import channels as store


def notebook_names() -> list[str]:
    return [f"research_notebook_{index:02d}_" + "x" * 24 for index in range(70)]


async def test_split_line_reply_uses_reply_token_once_and_distinct_push_keys(
    db: Sandbox, channel_env: Platforms
) -> None:
    service = runtime(db.registry)
    event = Inbound(id="long-line", chat="123", reply_token="reply-token", timestamp=time.time())
    try:
        parts = await service._send_reply(
            "line", event, "x" * 11000, key="line-long", language="en"
        )
        assert len(parts) == 3
        assert [message["method"] for message in channel_env.messages] == ["reply", "push", "push"]
        assert all(
            render.units(message["messages"][0]["text"]) <= 5000 for message in channel_env.messages
        )
        push_headers = [
            headers for path, _, headers in channel_env.requests if path.endswith("/push")
        ]
        assert len({headers["x-line-retry-key"] for headers in push_headers}) == 2
    finally:
        await service.close()


async def test_oversized_outage_reply_is_split_for_discord(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    request = _http.request
    attempts: list[int] = []

    async def limited_request(method: str, url: str, **kwargs: Any) -> Any:
        if url.endswith("/messages"):
            length = render.units(kwargs["data"]["content"])
            attempts.append(length)
            if length > 2000:
                raise DeliveryError("platform_http_400", permanent=True)
        return await request(method, url, **kwargs)

    monkeypatch.setattr(_http, "request", limited_request)
    event = Inbound(id="large-decline", chat="123", text="question")
    try:
        result = await service._reply_unavailable(
            "discord", event, "en", available=notebook_names(), gateway=True
        )
        assert result["state"] == "unavailable"
        assert len(channel_env.messages) > 1
        assert len(result["response"]["parts"]) == len(channel_env.messages)
        assert attempts and max(attempts) <= 2000
        sent = "".join(message["content"] for message in channel_env.messages)
        assert "research\\_notebook\\_69" in sent
    finally:
        await service.close()


async def test_oversized_slash_decline_uses_multiple_ephemeral_replies(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    import discord
    from discord import app_commands

    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        target = await store.bind(conn, "discord", "discord", "123", role="writer")
        await store.deselect(
            conn, "discord", "123", before_or_at=target.selected_at, winner_id=target.id + "z"
        )
        target = await store.binding(conn, target.id)
    locations = [Location(name, [target], "bound") for name in notebook_names()]
    commands: dict[str, Any] = {}
    followups: list[str] = []
    import asyncio

    stop = asyncio.Event()

    async def locate(account: str, event: Inbound) -> list[Location]:
        return locations

    async def defer(**kwargs: Any) -> None:
        assert kwargs == {"ephemeral": True}

    async def followup(text: str, **kwargs: Any) -> None:
        assert kwargs == {"ephemeral": True}
        if render.units(text) > 2000:
            raise ValueError("platform message limit")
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
        await commands["status"].callback(interaction, "")
        stop.set()

    def add_command(tree: Any, cmd: Any) -> None:
        commands[cmd.name] = cmd

    try:
        monkeypatch.setattr(service, "locate", locate)
        monkeypatch.setattr(discord.Client, "start", start)
        monkeypatch.setattr(app_commands.CommandTree, "add_command", add_command)
        adapter = service.adapter("discord")
        assert isinstance(adapter, Discord)
        await discord_gateway(service, "discord", adapter, stop)
        assert len(followups) > 1
        assert "research\\_notebook\\_69" in "".join(followups)
        assert not channel_env.messages
    finally:
        await service.close()
