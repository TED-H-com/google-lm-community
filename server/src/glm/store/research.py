"""Owner-only conversations. All reads and writes use one storage connection.

The snapshot is part of the assistant message's JSON. Reading it never hydrates
sources or updates approval. History sent to the planner excludes that JSON.
"""

from typing import Any

from glm.answer.types import Message, ModelRef
from glm.db.sql import Connection, execute, one, pagination, rows
from glm.dto import Page, new_id
from glm.research.types import CreateResearch, ResearchThread, Selection
from glm.store import audit, chat

THREAD_SELECT = """select t.*,
 (select count(*) from research_messages m where m.thread_id=t.id) message_count
 from research_threads t"""


async def get(conn: Connection, thread_id: str) -> ResearchThread:
    record = await one(conn, THREAD_SELECT + " where t.id=:id", {"id": thread_id})
    if not record:
        raise KeyError(thread_id)
    return ResearchThread.model_validate(record)


async def create(conn: Connection, body: CreateResearch) -> ResearchThread:
    thread_id = new_id()
    await execute(
        conn,
        "insert into research_threads(id,title,selection) values(:id,:title,:selection)",
        {"id": thread_id, "title": body.title, "selection": body.selection.model_dump()},
    )
    return await get(conn, thread_id)


async def listing(conn: Connection, limit: int, cursor: str | None) -> Page[ResearchThread]:
    records, after = await chat.thread_rows(conn, THREAD_SELECT, limit, cursor)
    return Page(items=[ResearchThread.model_validate(r) for r in records], next_cursor=after)


async def recover(conn: Connection, thread_id: str | None = None, *, restored: bool = False) -> int:
    predicate = "" if restored else " and generation_deadline<=systimestamp"
    return await execute(
        conn,
        """update research_messages set status='failed',generation_deadline=null,
        metadata=json_mergepatch(metadata,:patch returning json)
        where status='streaming' and (:thread is null or thread_id=:thread)"""
        + predicate,
        {
            "thread": thread_id,
            "patch": {
                "error": {
                    "code": "interrupted",
                    "detail": "Answer interrupted. Try again. / 回答中斷，請再試一次。",
                }
            },
        },
    )


async def ensure_idle(conn: Connection, thread_id: str) -> None:
    if not await one(
        conn, "select id from research_threads where id=:id for update", {"id": thread_id}
    ):
        raise KeyError(thread_id)
    await recover(conn, thread_id)
    if await one(
        conn,
        "select id from research_messages where thread_id=:id and status='streaming'",
        {"id": thread_id},
    ):
        raise chat.ThreadBusyError("A message is already generating in this thread")


async def rename(conn: Connection, thread_id: str, title: str) -> ResearchThread:
    await execute(
        conn,
        "update research_threads set title=:title,updated_at=systimestamp where id=:id",
        {"id": thread_id, "title": title},
    )
    return await get(conn, thread_id)


async def delete(conn: Connection, thread_id: str, message_id: str | None = None) -> None:
    await ensure_idle(conn, thread_id)
    if message_id is None:
        await execute(conn, "delete from research_threads where id=:id", {"id": thread_id})
    elif not await execute(
        conn,
        "delete from research_messages where id=:id and thread_id=:thread",
        {"id": message_id, "thread": thread_id},
    ):
        raise KeyError(message_id)


async def messages(
    conn: Connection, thread_id: str, limit: int, cursor: str | None
) -> Page[Message]:
    await get(conn, thread_id)
    await recover(conn, thread_id)
    records = await rows(
        conn,
        """select * from research_messages where thread_id=:thread
        and (:page_cursor is null or id>:page_cursor)
        order by id fetch first :page_limit rows only""",
        {**pagination(limit, cursor), "thread": thread_id},
    )
    items = [chat.message(row) for row in records[:limit]]
    return Page(items=items, next_cursor=items[-1].id if len(records) > limit else None)


def _metadata(message: Message) -> dict[str, Any]:
    value = message.model_dump(
        mode="json", exclude={"id", "thread_id", "role", "content", "status", "created_at"}
    )
    value.pop("markers", None)
    return value


async def start(
    conn: Connection,
    thread_id: str,
    content: str,
    model: ModelRef,
    selection: Selection,
    lifetime: float,
) -> tuple[list[Message], Message, Message]:
    await ensure_idle(conn, thread_id)
    records = await rows(
        conn,
        """select * from (select id, thread_id, role, status, content, created_at
        from research_messages where thread_id=:thread and status='completed'
        order by id desc fetch first 40 rows only) order by id""",
        {"thread": thread_id},
    )
    history = [Message.model_validate({**r, "content": r["content"] or ""}) for r in records]
    user, assistant = chat.new_exchange(thread_id, content, model)
    assistant.selection = selection
    for message in (user, assistant):
        await execute(
            conn,
            """insert into research_messages
            (id,thread_id,role,content,status,metadata,created_at,generation_deadline)
            values(:id,:thread,:role,:content,:status,:metadata,:created_at,
            case when :status='streaming' then systimestamp+numtodsinterval(:seconds,'SECOND')
            end)""",
            {
                "id": message.id,
                "thread": thread_id,
                "role": message.role,
                "content": message.content,
                "status": message.status,
                "metadata": _metadata(message),
                "created_at": message.created_at,
                "seconds": lifetime,
            },
        )
    await execute(
        conn, "update research_threads set updated_at=systimestamp where id=:id", {"id": thread_id}
    )
    return history, user, assistant


async def finish(conn: Connection, message: Message) -> Message:
    # Serialize in the same lock order as start/delete. A restored or expired
    # writer must never publish a successful answer, even to the SSE client.
    await one(
        conn, "select id from research_threads where id=:id for update", {"id": message.thread_id}
    )
    if not await execute(
        conn,
        """update research_messages set content=:content,status=:status,
        metadata=:metadata,generation_deadline=null where id=:id and thread_id=:thread
        and status='streaming' and generation_deadline>systimestamp""",
        {
            "content": message.content,
            "status": message.status,
            "metadata": _metadata(message),
            "id": message.id,
            "thread": message.thread_id,
        },
    ):
        await recover(conn, message.thread_id)
        row = await one(conn, "select * from research_messages where id=:id", {"id": message.id})
        if not row:
            raise KeyError(message.id)
        return chat.message(row)
    await execute(
        conn,
        "update research_threads set updated_at=systimestamp where id=:id",
        {"id": message.thread_id},
    )
    coverage = message.coverage.model_dump() if message.coverage else {}
    await audit.append(
        conn,
        "user:owner",
        "research.ask",
        detail={
            "searched": sum(s["status"] == "ok" for s in coverage.get("notebooks", [])),
            "citations": len(message.citations),
            "partial": bool(coverage.get("partial")),
        },
    )
    return message
