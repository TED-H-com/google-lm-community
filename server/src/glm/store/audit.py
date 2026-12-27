"""Append-only audit history. There is intentionally no update/delete repository operation."""

from glm.db.sql import Connection, execute, one, pagination, rows
from glm.dto import AuditEntry, JsonObject, Page, new_id
from glm.ops.proxy import client_address


async def append(
    conn: Connection,
    actor: str,
    action: str,
    *,
    target_kind: str | None = None,
    target_id: str | None = None,
    detail: JsonObject | None = None,
) -> AuditEntry:
    entry_id = new_id()
    await execute(
        conn,
        """insert into audit_log(id,actor,action,target_kind,target_id,detail)
        values(:id,:actor,:action,:kind,:target,:detail)""",
        {
            "id": entry_id,
            "actor": actor,
            "action": action,
            "kind": target_kind,
            "target": target_id,
            "detail": {
                **(detail or {}),
                **({"client_ip": ip} if (ip := client_address.get()) else {}),
            },
        },
    )
    return AuditEntry.model_validate(
        await one(conn, "select * from audit_log where id=:id", {"id": entry_id})
    )


async def list_entries(
    conn: Connection, *, limit: int = 50, cursor: str | None = None
) -> Page[AuditEntry]:
    result = await rows(
        conn,
        """select * from audit_log
        where (:page_cursor is null or id>:page_cursor)
        order by id fetch first :page_limit rows only""",
        pagination(limit, cursor),
    )
    items = [AuditEntry.model_validate(r) for r in result[:limit]]
    return Page(items=items, next_cursor=items[-1].id if len(result) > limit else None)
