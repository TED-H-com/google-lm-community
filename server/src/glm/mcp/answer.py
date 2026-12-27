"""External answers (MCP `ask`, OpenAI-compatible chat): a thin layer over `Answers`.

The answer itself — limits, deadline, planning, retrieval, progress, the owned model
stream, cancellation and persistence — is `Answers.events`. This module only adds the
bookkeeping of external threads (lock, imported history, audit, derived label) through
the service's hooks, and runs the event iterator in one owned task.
"""

from collections.abc import AsyncGenerator

from glm.answer.service import Answers, Prepared, conversation
from glm.answer.types import Message, MessageRequest
from glm.api.sse import Event
from glm.asyncio_tools import END, IDLE, StreamPump
from glm.db.sql import Connection
from glm.llm.base import Turn
from glm.mcp.auth import Access
from glm.store import audit, chat
from glm.store import mcp as store


class ExternalThread:
    """Hooks for a stored external thread (`mcp_threads`, MCP `thread_id`)."""

    def __init__(self, access: Access, client: str) -> None:
        self.access, self.client = access, client[:200]

    async def opening(self, conn: Connection, prepared: Prepared) -> None:
        # Lock first so two first calls cannot both import the client's history.
        await store.lock_thread(conn, prepared.thread_id)
        if prepared.history and not await chat.history(conn, prepared.thread_id):
            await store.seed_history(
                conn, prepared.thread_id, conversation(prepared.history, prepared.thread_id)
            )
        await audit.append(
            conn,
            self.access.actor,
            "mcp.answer",
            target_kind="thread",
            target_id=prepared.thread_id,
            detail={"token_name": self.access.name, "client_name": self.client},
        )

    async def closing(self, conn: Connection, prepared: Prepared, message: Message) -> None:
        await store.mark_derived(conn, message.id)


async def prepare(
    answers: Answers,
    slug: str,
    request: MessageRequest,
    access: Access,
    *,
    thread_id: str | None = None,
    history: list[Turn] | None = None,
    instructions: str = "",
    client: str = "unknown",
) -> Prepared:
    """An unstored exchange, or one continuing an external thread (requires write)."""
    if thread_id:
        access.require("write")
    return await answers.prepare_exchange(
        slug,
        thread_id,
        request,
        history=history,
        instructions=instructions,
        hooks=ExternalThread(access, client) if thread_id else None,
        # External threads are titled from the first question when they are bound.
        auto_title=False,
    )


async def run(
    answers: Answers, prepared: Prepared, idle: float = 1.0
) -> AsyncGenerator[Event | None, None]:
    """The service's events from one owned task; None when nothing arrived for `idle` s.

    Closing this iterator (or cancelling its reader) stops and joins the answer, which
    then saves a stored message as `cancelled`.
    """
    async with StreamPump(answers.events(prepared)) as pump:
        while True:
            event = await pump.poll(idle)
            if event is END:
                return
            yield None if event is IDLE else event
