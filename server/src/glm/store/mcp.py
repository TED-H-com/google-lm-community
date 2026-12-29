"""Small, batched projections and isolated external conversation bindings."""

import hashlib
from typing import Any

import oracledb

from glm.answer.types import Message
from glm.api.errors import APIError
from glm.db.sql import Connection, execute, executemany, one, rows
from glm.dto import new_id
from glm.store import chat


async def published_source(conn: Connection, doc_key: str, producer: str | None) -> str:
    matches = await rows(
        conn,
        """select s.id from publish_documents d
           join publish_producers p on p.id=d.producer_id
           join sources s on s.id=d.source_id and s.publisher_document_id=d.id
           where d.doc_key=:doc_key and (:producer is null or p.name=:producer)
             and s.deleted_at is null fetch first 2 rows only""",
        {"doc_key": doc_key, "producer": producer},
    )
    if not matches:
        raise KeyError(doc_key)
    if len(matches) > 1:
        raise APIError(
            400,
            "ambiguous_doc_key",
            "doc_key matches documents of more than one producer; pass producer",
        )
    return matches[0]["id"]


async def version_history(
    conn: Connection, source_id: str, current: int, limit: int
) -> list[dict[str, Any]]:
    """Pin the upper bound to the version from the metadata read."""
    return await rows(
        conn,
        """select v.version,v.created_at,v.content_sha256,v.char_count chars
           from source_versions v join sources s on s.id=v.source_id
           where s.id=:id and s.deleted_at is null and v.version<=:ver
           order by v.version desc fetch first :n rows only""",
        {"id": source_id, "ver": current, "n": limit},
    )


async def info(conn: Connection) -> dict[str, Any]:
    row = await one(
        conn,
        """select title,description,updated_at,
        (select nvl(sum(bytes),0) from user_segments) storage_bytes,
        (select max(updated_at) from sources where deleted_at is null) source_updated_at
        from notebook""",
    )
    if row is None:
        raise KeyError("notebook")
    counts = await rows(
        conn, "select status,count(*) n from sources where deleted_at is null group by status"
    )
    return {**row, "source_counts": {r["status"]: r["n"] for r in counts}}


async def bind_thread(conn: Connection, actor: str, user: str, title: str) -> str:
    # Hash client identifiers; scope them to the authenticated identity within this notebook.
    digest = hashlib.sha256((actor + "\0" + user).encode()).hexdigest()
    # Lock the singleton only for this short transaction; serialize first-use races.
    await one(conn, "select id from notebook for update")
    row = await one(conn, "select thread_id from mcp_threads where user_hash=:h", {"h": digest})
    if row:
        return row["thread_id"]
    thread = await chat.create_thread(conn, title[:80])
    await execute(
        conn,
        "insert into mcp_threads(user_hash,thread_id,actor) values(:h,:t,:a)",
        {"h": digest, "t": thread.id, "a": actor},
    )
    return thread.id


async def claim_thread(conn: Connection, thread_id: str, actor: str) -> None:
    # An external thread header cannot attach to another token's or a REST-created thread.
    row = await one(conn, "select actor from mcp_threads where thread_id=:t", {"t": thread_id})
    if row is None or row["actor"] != actor:
        raise KeyError("Unknown external thread for this credential")


async def seed_history(conn: Connection, thread_id: str, history: list[Message]) -> None:
    """Import the initial client history once; assistant text is explicitly derived."""
    await executemany(
        conn,
        """insert into messages(id,thread_id,role,content,status,metadata)
        values(:id,:thread,:role,:content,'completed',:metadata)""",
        [
            {
                "id": new_id(),
                "thread": thread_id,
                "role": item.role,
                "content": item.content,
                "metadata": {
                    "provenance": "derived" if item.role == "assistant" else "original",
                    "imported_history": True,
                },
            }
            for item in history
        ],
        {"content": oracledb.DB_TYPE_CLOB, "metadata": oracledb.DB_TYPE_JSON},
    )


async def mark_derived(conn: Connection, message_id: str) -> None:
    """Label a model-written message derived without touching its other metadata."""
    await execute(
        conn,
        """update messages set metadata=json_mergepatch(
          json_serialize(metadata returning clob),:patch returning json)
        where id=:id and (json_value(metadata,'$.provenance') is null
        or json_value(metadata,'$.provenance') != 'derived')""",
        {"id": message_id, "patch": {"provenance": "derived"}},
    )


# Stored CLOBs count UTF-16 code units; offsets here are Unicode code points. The
# function walks the CLOB inside the database in pieces (no text leaves it) to turn the
# code-point range into unit offsets, then returns only that range.
READ_TEXT = """with function code_point_page(c clob, a number, b number) return clob is
  pos pls_integer := 1;
  cp pls_integer := 0;
  ua pls_integer := null;
  piece varchar2(32767);
  amount pls_integer;
  n pls_integer;
begin
  if a <= 0 then ua := 1; end if;
  loop
    exit when ua is not null and cp >= b;
    amount := 8000;
    begin
      piece := dbms_lob.substr(c, amount, pos);
    exception when others then
      -- ORA-22831: the piece would end inside a surrogate pair.
      amount := 7999;
      piece := dbms_lob.substr(c, amount, pos);
    end;
    exit when piece is null;
    n := length4(piece);
    if ua is null and cp + n >= a then
      ua := pos + length2(substr4(piece, 1, a - cp));
    end if;
    if cp + n >= b then
      return substr(c, ua, pos + length2(substr4(piece, 1, b - cp)) - ua);
    end if;
    cp := cp + n;
    pos := pos + length2(piece);
  end loop;
  if ua is null then return null; end if;
  return substr(c, ua, pos - ua);
end;
select v.version, v.char_count, v.content_sha256, s.id source_id, s.title, s.kind, s.provenance,
  case when s.provenance='derived' and s.approved_version=s.current_version
    and s.approved_version=v.version then 1 else 0 end as approved,
  case when :b > :a then code_point_page(v.text_content, :a, :b) end text
from source_versions v join sources s on s.id=v.source_id
where s.id=:s and s.deleted_at is null
and v.version=coalesce(cast(:v as number), s.current_version)"""


async def read_text(
    conn: Connection, source_id: str, version: int | None, start: int, end: int
) -> dict[str, Any]:
    """Code points [start, end) of a source version, clamped to its length, in one round trip.

    The caller clamps `end` with the returned `char_count` when it needs exact page ends.
    """
    row = await one(conn, READ_TEXT, {"s": source_id, "v": version, "a": start, "b": end})
    if row is None:
        raise KeyError(source_id)
    row["text"] = row["text"] or ""
    return row


async def passages_by_id(conn: Connection, chunk_id: str, neighbors: int) -> list[dict[str, Any]]:
    """Resolve the handle, visible source, version hash and neighbors in one snapshot."""
    return await rows(
        conn,
        """select c.*,s.title source_title,s.kind source_kind,s.provenance,v.content_sha256,
          case when s.provenance='derived' and s.approved_version=s.current_version
            and s.approved_version=c.version then 1 else 0 end as approved
        from chunks target join chunks c
          on c.source_id=target.source_id and c.version=target.version
        join sources s on s.id=c.source_id
        join source_versions v on v.source_id=c.source_id and v.version=c.version
        where target.id=:id and s.deleted_at is null
          and c.ordinal between target.ordinal-:n and target.ordinal+:n order by c.ordinal""",
        {"id": chunk_id, "n": neighbors},
    )


async def passages_in_range(
    conn: Connection, source_id: str, version: int, start: int, end: int, neighbors: int
) -> list[dict[str, Any]]:
    """Passages of one version overlapping [start, end), with `neighbors` on each side."""
    return await rows(
        conn,
        """with hit as (select min(ordinal) lo, max(ordinal) hi from chunks
          where source_id=:s and version=:v and char_start<:e and char_end>:b)
        select c.*,s.title source_title,s.kind source_kind,s.provenance,
          case when s.provenance='derived' and s.approved_version=s.current_version
            and s.approved_version=c.version then 1 else 0 end as approved
        from chunks c join sources s on s.id=c.source_id cross join hit
        where c.source_id=:s and c.version=:v and s.deleted_at is null
        and c.ordinal between hit.lo-:n and hit.hi+:n order by c.ordinal""",
        {"s": source_id, "v": version, "b": start, "e": end, "n": neighbors},
    )


async def lock_thread(conn: Connection, thread_id: str) -> None:
    if not await one(conn, "select id from threads where id=:id for update", {"id": thread_id}):
        raise KeyError(thread_id)
