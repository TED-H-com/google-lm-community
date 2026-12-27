"""Interrupt the completion transaction after the trace contains verified spans."""

import asyncio
from pathlib import Path

import pytest
from answer_data import PASSAGES, seed
from archive_support import fake_profiles
from conftest import Sandbox
from test_answers import thread

from glm.answer.service import Answers, Prepared
from glm.answer.types import Message, MessageRequest
from glm.db.sql import Connection
from glm.store import chat


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_interrupted_completion_removes_attribution(
    db: Sandbox, tmp_path: Path, status: str
) -> None:
    await seed(db.registry, db.slug, PASSAGES[1:2])
    answers = Answers(db.registry, fake_profiles(tmp_path))
    completed_ids: list[str] = []

    class Interrupt:
        async def opening(self, conn: Connection, prepared: Prepared) -> None:
            pass

        async def closing(self, conn: Connection, prepared: Prepared, message: Message) -> None:
            if message.status == "completed":
                trace = await chat.get_trace(conn, message.id)
                assert trace["citation_quote_attribution"][0]["spans"]
                completed_ids.append(message.id)
                if status == "cancelled":
                    raise asyncio.CancelledError
                raise RuntimeError("interrupt completion")

    prepared = await answers.prepare_exchange(
        db.slug,
        await thread(db),
        MessageRequest(content="Photovoltaic panels"),
        hooks=Interrupt(),
        auto_title=False,
    )

    async def consume() -> None:
        async for _ in answers.events(prepared):
            pass

    if status == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await consume()
    else:
        await consume()
    [message_id] = completed_ids
    async with db.connection() as conn:
        saved = await chat.get_message(conn, message_id)
        assert saved.status == status
        assert "citation_quote_attribution" not in await chat.get_trace(conn, message_id)
