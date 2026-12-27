"""Chat persistence; citations deliberately have no foreign key to mutable source data."""

import base64
import json
from datetime import datetime
from typing import Any

import oracledb

from glm.answer.citations import judge_support
from glm.answer.settings import AnswerSettings
from glm.answer.types import Citation, Message, ModelRef, Thread
from glm.db.sql import Connection, execute, executemany, one, pagination, rows
from glm.dto import Page, new_id, now, utc
from glm.llm.settings import ModelSettings

THREAD_SELECT = """select t.*,
 (select count(*) from messages m where m.thread_id=t.id) message_count,
 (select content from messages m where m.thread_id=t.id
 order by id desc fetch first 1 row only) last_message_preview
 from threads t"""


class ThreadBusyError(Exception):
    pass


def thread(row: dict[str, Any]) -> Thread:
    if row.get("last_message_preview"):
        row["last_message_preview"] = row["last_message_preview"][:200]
    return Thread.model_validate(row)


async def get_thread(conn: Connection, thread_id: str) -> Thread:
    row = await one(conn, THREAD_SELECT + " where t.id=:id", {"id": thread_id})
    if row is None:
        raise KeyError(thread_id)
    return thread(row)


async def create_thread(conn: Connection, title: str | None = None) -> Thread:
    value = Thread(
        id=new_id(), title=title or "New conversation", created_at=now(), updated_at=now()
    )
    await execute(
        conn,
        "insert into threads(id,title,created_at,updated_at) "
        "values(:id,:title,:created_at,:updated_at)",
        value.model_dump(exclude={"message_count", "last_message_preview"}),
    )
    return value


async def thread_rows(
    conn: Connection, select: str, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """Keyset pagination shared by the two disjoint conversation stores."""
    pagination(limit, None)
    binds: dict[str, Any] = {"n": limit + 1}
    where = ""
    if cursor:
        try:
            stamp, thread_id = json.loads(base64.urlsafe_b64decode(cursor))
            pagination(limit, thread_id)
            date = datetime.fromisoformat(stamp)
            if date.tzinfo is None:
                raise ValueError("Thread cursor requires a timezone")
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid thread cursor") from exc
        binds.update({"stamp": date.isoformat(timespec="microseconds"), "last_id": thread_id})
        stamp_sql = "to_timestamp_tz(:stamp, 'YYYY-MM-DD\"T\"HH24:MI:SS.FF6TZH:TZM')"
        where = f" where (t.updated_at<{stamp_sql} or (t.updated_at={stamp_sql} and t.id<:last_id))"
    result = await rows(
        conn,
        select + where + " order by t.updated_at desc,t.id desc fetch first :n rows only",
        binds,
    )
    items = result[:limit]
    next_cursor = None
    if len(result) > limit:
        next_cursor = base64.urlsafe_b64encode(
            json.dumps([utc(items[-1]["updated_at"]).isoformat(), items[-1]["id"]]).encode()
        ).decode()
    return items, next_cursor


async def list_threads(
    conn: Connection, limit: int = 50, cursor: str | None = None
) -> Page[Thread]:
    records, next_cursor = await thread_rows(conn, THREAD_SELECT, limit, cursor)
    items = [thread(row) for row in records]
    return Page(items=items, next_cursor=next_cursor)


async def rename_thread(
    conn: Connection, thread_id: str, title: str, *, automatic: bool = False
) -> Thread:
    suffix = " and title='New conversation'" if automatic else ""
    await execute(
        conn,
        "update threads set title=:title,updated_at=systimestamp where id=:id" + suffix,
        {"id": thread_id, "title": title[:400]},
    )
    return await get_thread(conn, thread_id)


async def delete_thread(conn: Connection, thread_id: str) -> None:
    locked = await one(conn, "select id from threads where id=:id for update", {"id": thread_id})
    if locked is None:
        raise KeyError(thread_id)
    if await one(
        conn,
        "select id from messages where thread_id=:id and status='streaming'",
        {"id": thread_id},
    ):
        raise ThreadBusyError("A message is still generating in this thread")
    await execute(conn, "delete from threads where id=:id", {"id": thread_id})


def message(row: dict[str, Any]) -> Message:
    return Message.model_validate({**row, **row["metadata"], "content": row["content"] or ""})


async def attach_citations(conn: Connection, messages: list[Message]) -> None:
    if not messages:
        return
    found = {m.id: m for m in messages}
    records = await rows(
        conn,
        """select mc.message_id,mc.snapshot,
      case when s.id is not null and s.deleted_at is null and v.version is not null
      then 1 else 0 end available,
      case when s.deleted_at is null and s.provenance='derived'
      and s.current_version=v.version and s.approved_version=v.version
      then 1 else 0 end approved
      from message_citations mc left join sources s on s.id=mc.source_id
      left join source_versions v on v.source_id=mc.source_id
      and v.version=json_value(mc.snapshot, '$.version' returning number)
      where mc.message_id in (select value from json_table(:ids,'$[*]'
      columns(value varchar2(26) path '$')))
      order by mc.marker""",
        {"ids": json.dumps(list(found))},
    )
    for row in records:
        found[row["message_id"]].citations.append(
            Citation.model_validate(
                {
                    **row["snapshot"],
                    "available": bool(row["available"]),
                    "approved": bool(row["approved"]),
                }
            )
        )
    for m in messages:
        if m.role == "assistant" and m.status == "completed":
            m.support = judge_support(m.citations)

    aliases = [
        alias
        for m in messages
        if m.page and isinstance(m.page.get("aliases"), dict)
        for alias in m.page["aliases"].values()
        if isinstance(alias, dict)
    ]
    targets = {
        (alias["source_id"], alias["version"])
        for alias in aliases
        if isinstance(alias.get("source_id"), str) and isinstance(alias.get("version"), int)
    }
    approved = set()
    if targets:
        states = await rows(
            conn,
            """select t.source_id,t.version from json_table(:targets,'$[*]' columns(
              source_id varchar2(26) path '$.source_id', version number path '$.version'
            )) t join sources s on s.id=t.source_id
            join source_versions v on v.source_id=s.id and v.version=t.version
            where s.deleted_at is null and s.provenance='derived'
            and s.current_version=v.version and s.approved_version=v.version""",
            {"targets": json.dumps([{"source_id": sid, "version": v} for sid, v in targets])},
        )
        approved = {(row["source_id"], row["version"]) for row in states}
    for alias in aliases:
        alias["approved"] = (alias.get("source_id"), alias.get("version")) in approved


async def get_message(conn: Connection, message_id: str) -> Message:
    row = await one(conn, "select * from messages where id=:id", {"id": message_id})
    if row is None:
        raise KeyError(message_id)
    value = message(row)
    await attach_citations(conn, [value])
    return value


async def list_messages(
    conn: Connection, thread_id: str, limit: int = 50, cursor: str | None = None
) -> Page[Message]:
    await get_thread(conn, thread_id)
    await recover_interrupted(conn, thread_id=thread_id)
    binds = {**pagination(limit, cursor), "thread": thread_id}
    records = await rows(
        conn,
        """select * from messages where thread_id=:thread
        and (:page_cursor is null or id>:page_cursor)
        order by id fetch first :page_limit rows only""",
        binds,
    )
    items = [
        message({**row, "metadata": {**(row["metadata"] or {}), "page": None}})
        for row in records[:limit]
    ]
    await attach_citations(conn, items)
    return Page(items=items, next_cursor=items[-1].id if len(records) > limit else None)


async def history(conn: Connection, thread_id: str) -> list[Message]:
    records = await rows(
        conn,
        """select * from (select * from messages where thread_id=:id
        and status='completed' order by id desc fetch first 40 rows only) order by id""",
        {"id": thread_id},
    )
    return [message(row) for row in records]


def new_exchange(thread_id: str, content: str, model: ModelRef) -> tuple[Message, Message]:
    user = Message(
        id=new_id(),
        thread_id=thread_id,
        role="user",
        content=content,
        status="completed",
        created_at=now(),
    )
    assistant = Message(
        id=new_id(),
        thread_id=thread_id,
        role="assistant",
        provenance="derived",
        status="streaming",
        model=model,
        created_at=now(),
    )
    return user, assistant


async def start_exchange(
    conn: Connection,
    thread_id: str,
    content: str,
    model: ModelRef,
    *,
    generation_seconds: float | None = None,
    locked: bool = False,
) -> tuple[Message, Message]:
    if not locked:
        await lock_thread(conn, thread_id)
        await ensure_idle(conn, thread_id)
    user, assistant = new_exchange(thread_id, content, model)
    await executemany(
        conn,
        """insert into messages(id,thread_id,role,content,status,metadata,created_at)
        values(:id,:thread_id,:role,:content,:status,:metadata,:created_at)""",
        [
            {
                "id": m.id,
                "thread_id": m.thread_id,
                "role": m.role,
                "content": m.content,
                "status": m.status,
                "metadata": {
                    **({"provenance": m.provenance} if m.provenance is not None else {}),
                    "model": m.model.model_dump() if m.model else None,
                    "generation_seconds": generation_seconds,
                },
                "created_at": m.created_at,
            }
            for m in (user, assistant)
        ],
        {
            "content": oracledb.DB_TYPE_CLOB,
            "metadata": oracledb.DB_TYPE_JSON,
            "created_at": oracledb.DB_TYPE_TIMESTAMP_TZ,
        },
    )
    await execute(
        conn, "update threads set updated_at=systimestamp where id=:id", {"id": thread_id}
    )
    return user, assistant


async def save_trace(conn: Connection, message_id: str, trace: dict[str, Any]) -> None:
    await execute(
        conn,
        """merge into retrieval_traces t using (select :id id from dual) s on (t.message_id=s.id)
        when matched then update set trace=:trace
        when not matched then insert(message_id,trace) values(:id,:trace)""",
        {"id": message_id, "trace": trace},
    )


async def get_trace(conn: Connection, message_id: str) -> dict[str, Any]:
    row = await one(
        conn, "select trace from retrieval_traces where message_id=:id", {"id": message_id}
    )
    if row is None:
        raise KeyError(message_id)
    return row["trace"]


async def finish(conn: Connection, value: Message, trace: dict[str, Any]) -> None:
    metadata = value.model_dump(
        mode="json",
        exclude={
            "id",
            "thread_id",
            "role",
            "content",
            "status",
            "created_at",
            "citations",
            "support",
            "markers",
        },
    )
    metadata.pop("markers", None)
    changed = await execute(
        conn,
        "update messages set content=:content,status=:status,metadata=:metadata "
        "where id=:id and (status='streaming' or (:status='cancelled' and status='cancelled'))",
        {"id": value.id, "content": value.content, "status": value.status, "metadata": metadata},
    )
    if not changed:
        return  # A recovery reader already closed an expired writer; never resurrect it.
    if value.status == "cancelled":
        await execute(conn, "delete from message_citations where message_id=:id", {"id": value.id})
    await executemany(
        conn,
        """insert into message_citations(message_id,marker,source_id,chunk_id,snapshot)
        values(:message_id,:marker,:source_id,:chunk_id,:snapshot)""",
        [
            {
                "message_id": value.id,
                "marker": c.marker,
                "source_id": c.source_id,
                "chunk_id": c.chunk_id,
                "snapshot": c.model_dump(),
            }
            for c in value.citations
        ],
        {"snapshot": oracledb.DB_TYPE_JSON},
    )
    await save_trace(conn, value.id, trace)
    await execute(
        conn, "update threads set updated_at=systimestamp where id=:id", {"id": value.thread_id}
    )


async def lock_thread(conn: Connection, thread_id: str) -> None:
    """Lock the thread row for update or raise KeyError when it does not exist."""
    locked = await one(conn, "select id from threads where id=:id for update", {"id": thread_id})
    if not locked:
        raise KeyError(thread_id)


async def ensure_idle(conn: Connection, thread_id: str) -> None:
    if await one(
        conn,
        "select id from messages where thread_id=:id and status='streaming'",
        {"id": thread_id},
    ):
        raise ThreadBusyError("A message is already generating in this thread")


async def recover_interrupted(
    conn: Connection, *, thread_id: str | None = None, max_age_seconds: float | None = None
) -> int:
    """Age-based recovery, safe across API processes; no ownership inferred from startup."""
    if max_age_seconds is None:
        max_age_seconds = ModelSettings().model_timeout + AnswerSettings().answer_recovery_margin
    return await execute(
        conn,
        """update messages set status='failed',
        metadata=json_mergepatch(json_serialize(metadata returning clob),:patch returning json)
        where status='streaming' and (:thread is null or thread_id=:thread)
        and created_at + numtodsinterval(coalesce(
          json_value(metadata,'$.generation_seconds' returning number null on error),:age),
          'SECOND') < systimestamp""",
        {
            "thread": thread_id,
            "age": max_age_seconds,
            "patch": {
                "error": {
                    "code": "interrupted",
                    "detail": (
                        "This answer was interrupted before it could finish. Please try again."
                    ),
                }
            },
        },
    )
