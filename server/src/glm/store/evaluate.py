"""Evaluation inventory: batch reads, no per-question metadata lookups or new tables."""

from typing import Any

from glm.db.sql import Connection, execute, identifier, one, rows


async def inventory(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select s.id,s.title,s.status,s.provenance,s.metadata,s.current_version version,
        v.text_content text from sources s left join source_versions v
        on v.source_id=s.id and v.version=s.current_version where s.deleted_at is null""",
    )


async def passage_ranges(conn: Connection) -> dict[str, dict[str, Any]]:
    """Read current source/version coordinates without fetching passage text."""
    data = await rows(
        conn,
        """select c.id,c.source_id,c.version,c.char_start,c.char_end
        from chunks c join sources s on s.id=c.source_id and s.current_version=c.version
        where s.deleted_at is null""",
    )
    return {row["id"]: row for row in data}


async def build_jobs(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select j.id,j.state,j.last_error,j.result from jobs j
        join sources s on s.latest_ingest_job=j.id
        where json_value(s.metadata,'$.evaluation.document') is not null""",
    )


async def embedding_config(conn: Connection) -> dict[str, Any]:
    from glm.store import vectors

    active = await vectors.active(conn)
    return {
        "provider": active.provider,
        "model": active.model,
        "dims": active.dims,
        "params": active.params,
    }


async def schema_exists(conn: Connection, name: str) -> bool:
    return (
        await one(conn, "select username from all_users where username=:u", {"u": name}) is not None
    )


async def drop_owned_schema(conn: Connection, name: str) -> None:
    # The disposable runner supplies only the name it just generated, never a registry entry.
    import re

    if not re.fullmatch(r"GLMT_[0-9A-F]{24}", name):
        raise ValueError("Invalid disposable evaluation schema")
    await execute(conn, f"drop user {identifier(name)} cascade")


async def seed_thread(
    conn: Connection,
    title: str,
    previous_question: str | None = None,
    previous_answer: str | None = None,
) -> str:
    from glm.answer.types import ModelRef
    from glm.store import chat

    thread = await chat.create_thread(conn, title=title)
    if previous_question and previous_answer:
        _, assistant = await chat.start_exchange(
            conn,
            thread.id,
            previous_question,
            ModelRef(profile="eval:seed", provider="eval", model="seed"),
        )
        assistant.content = previous_answer
        assistant.status = "completed"
        assistant.evidence = "grounded"
        await chat.finish(conn, assistant, {"seeded": True})
    return thread.id


async def get_trace(conn: Connection, message_id: str) -> dict[str, Any]:
    from glm.store import chat

    return await chat.get_trace(conn, message_id)
