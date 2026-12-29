"""Content-free MCP and /ctx reads. Each insert removes up to 100 expired rows."""

from datetime import datetime
from typing import Any

from glm.db.sql import Connection, execute, rows
from glm.dto import AccessToken, new_id


async def append(
    conn: Connection,
    *,
    token: AccessToken | None,
    surface: str,
    operation: str,
    source_ids: list[str],
    outcome: str,
    client: str | None,
    protocol_version: str | None,
    traceparent: str | None,
    days: int,
) -> None:
    ids = list(dict.fromkeys(source_ids))
    await execute(
        conn,
        """begin
          insert into read_audit
            (id,principal,token_name,token_id,surface,operation,source_ids,source_count,
             outcome,traceparent,client_name_unverified,protocol_version)
          values (:id,:principal,:token_name,:token_id,:surface,:operation,:ids,:n,
                  :outcome,:traceparent,:client_name,:protocol_version);
          delete from read_audit
          where created_at < systimestamp - numtodsinterval(:days,'DAY') and rownum <= 100;
        end;""",
        {
            "id": new_id(),
            "principal": "token" if token else "owner",
            "token_name": token.name if token else None,
            "token_id": token.id if token else None,
            "surface": surface,
            "operation": operation,
            "ids": ids[:50],
            "n": len(ids),
            "outcome": outcome,
            "traceparent": traceparent,
            "client_name": client[:200] if client else None,
            "protocol_version": protocol_version,
            "days": days,
        },
    )


async def recent(
    conn: Connection, *, since: datetime | None, token: str | None, limit: int
) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select * from read_audit
           where (:since is null or created_at>=:since)
           and (:token is null or token_name=:token)
           order by created_at desc,id desc fetch first :n rows only""",
        {"since": since, "token": token, "n": limit},
    )
