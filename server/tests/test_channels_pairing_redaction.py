"""Successful pairing does not persist the redeemed code in channel events."""

# ruff: noqa: F811
import json

import pytest
from channels_support import Platforms
from conftest import Sandbox
from test_channels import channel_env  # noqa: F401

from glm.channels.service import runtime
from glm.channels.types import Inbound
from glm.db.sql import rows, transaction
from glm.store import channels as store


@pytest.mark.parametrize("stored_in", ["receipt", "delivery"])
async def test_redeemed_pair_code_is_not_persisted(
    db: Sandbox, channel_env: Platforms, stored_in: str
) -> None:
    service = runtime(db.registry)
    async with db.connection() as conn, transaction(conn):
        code = await store.pair_code(conn, "tg", "writer")
    event = Inbound(
        id="pair-redact", chat="123", user="42", title="Test chat", text=f"/pair {code.code}"
    )
    try:
        first = await service.submit("tg", event)
        async with db.connection() as conn:
            receipt = await store.receipt(conn, "tg", event)
            deliveries = await rows(
                conn,
                "select context from channel_deliveries where binding_id=:binding",
                {"binding": first["binding_id"]},
            )
        assert receipt is not None and len(deliveries) == 1
        saved = receipt["event"] if stored_in == "receipt" else deliveries[0]["context"]["event"]
        contains_code = code.code in json.dumps(saved)
        assert not contains_code, "A redeemed pairing code was persisted in the channel event"
        assert saved["text"] == "/pair"
        assert (saved["id"], saved["chat"], saved["user"], saved["title"]) == (
            event.id,
            event.chat,
            event.user,
            event.title,
        )
        replay = await service.submit("tg", event)
        assert replay["id"] == first["id"]
        async with db.connection() as conn:
            again = await rows(
                conn,
                "select id from channel_deliveries where binding_id=:binding",
                {"binding": first["binding_id"]},
            )
        assert len(again) == 1
    finally:
        await service.close()
