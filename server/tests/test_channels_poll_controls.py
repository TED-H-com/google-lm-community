"""Additional boundary checks for the independent polling review."""

# ruff: noqa: F811
import logging
from typing import Any

import pytest
from channels_support import Platforms, telegram
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401
from test_channels_poll import drive

from glm.channels.service import runtime
from glm.channels.types import Inbound, NotebookUnavailableError


@pytest.mark.parametrize(
    "kind", ["edited_message", "channel_post", "edited_channel_post", "service"]
)
async def test_ignored_chat_updates_stay_behind_a_deferred_message_across_passes(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    ignored = telegram("ignored", 700)
    if kind == "service":
        ignored["message"]["new_chat_title"] = "changed title"
    else:
        ignored[kind] = ignored.pop("message")
    channel_env.updates[:] = [
        telegram("old A", 501),
        telegram("B", 600, 456),
        ignored,
        telegram("new A", 900),
    ]
    adapter = service.adapter("tg")
    parse = adapter.receive
    parsed: list[int] = []
    recovered = False

    def hold(update: dict[str, Any]) -> list[Inbound]:
        parsed.append(update["update_id"])
        if update["update_id"] == 501 and not recovered:
            raise NotebookUnavailableError("injected head outage")
        return parse(update)

    monkeypatch.setattr(adapter, "receive", hold)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        nonlocal recovered
        if count == 2:
            assert parsed == [501, 600]
            assert data.get("offset") is None
            recovered = True
        if count == 3:
            assert parsed == [501, 600, 501, 700, 900]
            assert data.get("offset") == 901
        return count == 3

    try:
        await drive(service, monkeypatch, inspect)
        assert len(channel_env.messages) == 3
    finally:
        await service.close()


async def test_failure_after_submission_keeps_the_completed_runtime_outcome(
    db: Sandbox, channel_env: Platforms, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.updates[:] = [telegram("A", 501), telegram("B", 520, 456)]
    submit = service.submit_batch
    failed = False

    async def fail_after_result(
        account: str, events: list[Inbound], **kwargs: Any
    ) -> list[dict[str, Any]]:
        nonlocal failed
        result = await submit(account, events, **kwargs)
        if events[0].id == "501" and not failed:
            failed = True
            raise ConnectionError("injected failure after successful submission")
        return result

    monkeypatch.setattr(service, "submit_batch", fail_after_result)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        assert data.get("offset") == (521 if count == 3 else None)
        if count > 1:
            assert len(channel_env.messages) == 2
        return count == 3

    try:
        await drive(service, monkeypatch, inspect)
        assert not service._accepted_ingress
    finally:
        await service.close()


async def test_full_window_warning_survives_fetch_error_and_rearms_for_next_head(
    db: Sandbox,
    channel_env: Platforms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = runtime(db.registry)
    service.settings.channel_poll_backoff = 0.01
    channel_env.retry_after = 0
    adapter = service.adapter("tg")
    parse = adapter.receive
    held = {501, 701}
    channel_env.updates[:] = [telegram("held", 501)] + [
        telegram("B", uid, 456) for uid in range(502, 601)
    ]

    def hold(update: dict[str, Any]) -> list[Inbound]:
        if update["update_id"] in held:
            raise NotebookUnavailableError("injected head outage")
        return parse(update)

    monkeypatch.setattr(adapter, "receive", hold)

    async def inspect(count: int, data: dict[str, Any]) -> bool:
        if count == 2:
            channel_env.faults["getUpdates"] = [503]
        if count == 4:
            held.remove(501)
        if count == 5:
            assert data.get("offset") == 601
            channel_env.updates[:] = [telegram("held", 701)] + [
                telegram("B", uid, 456) for uid in range(702, 801)
            ]
        if count == 7:
            held.remove(701)
        if count == 8:
            assert data.get("offset") == 801
        return count == 8

    caplog.set_level(logging.DEBUG, logger="glm.channels.runner")
    try:
        await drive(service, monkeypatch, inspect)
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "window_stalled:" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert "window_stalled:501" in warnings[0]
        assert "window_stalled:701" in warnings[1]
        assert len(channel_env.messages) == 200
    finally:
        await service.close()
