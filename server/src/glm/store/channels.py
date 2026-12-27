"""Channel SQL. All writes participate in the caller's short transaction."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import oracledb

from glm.channels.types import Binding, Inbound, NotebookUnavailableError, PairCode, Role
from glm.db import events
from glm.db.sql import Connection, execute, executemany, one, rows
from glm.dto import new_id, now
from glm.store import audit, jobs


class BindingUnavailable(KeyError):
    """The binding check failed before acceptance wrote anything."""


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def pair_code(conn: Connection, account: str, role: Role, ttl: int = 900) -> PairCode:
    code = secrets.token_urlsafe(18)
    expires = now() + timedelta(seconds=ttl)
    await execute(
        conn,
        "insert into channel_pairings(code_hash,account,role,expires_at) "
        "values(:hash,:account,:role,:expires)",
        {"hash": digest(code), "account": account, "role": role, "expires": expires},
    )
    return PairCode(code=code, message=f"/pair {code}", expires_at=expires)


async def bindings(
    conn: Connection, account: str | None = None, chat: str | None = None
) -> list[Binding]:
    found = await rows(
        conn,
        """select * from channel_bindings where revoked_at is null
        and (:account is null or account=:account) and (:chat is null or chat_id=:chat)
        order by selected_at desc,id""",
        {"account": account, "chat": chat},
    )
    return [Binding.model_validate(row) for row in found]


def _peer_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    # Restore empties and reloads these tables over several commits. Only an open
    # fence in the same statement makes a missing right-hand row conclusive.
    if row is None or row.pop("fence_closed") != 0:
        raise NotebookUnavailableError("Cannot read channel routing during restore")
    return row if row["id"] is not None else None


async def peer_binding_row(conn: Connection, account: str, chat: str) -> dict[str, Any] | None:
    """A chat has at most one binding per account (channel_binding_chat)."""
    row = await one(
        conn,
        """select f.closed as fence_closed, b.* from archive_fence f
        left join channel_bindings b
          on b.account=:account and b.chat_id=:chat and b.revoked_at is null
        where f.singleton=1""",
        {"account": account, "chat": chat},
    )
    return _peer_row(row)


async def binding(conn: Connection, identity: str) -> Binding:
    row = await one(conn, "select * from channel_bindings where id=:id", {"id": identity})
    if row is None:
        raise KeyError(identity)
    return Binding.model_validate(row)


async def bind(
    conn: Connection,
    account: str,
    channel: str,
    chat: str,
    title: str = "",
    role: Role = "reader",
    language: str = "en",
) -> Binding:
    existing = await one(
        conn,
        "select id,revoked_at from channel_bindings where account=:account and chat_id=:chat",
        {"account": account, "chat": chat},
    )
    if existing and existing["revoked_at"] is not None:
        await one(conn, "select id from notebook for update")
        current = await one(
            conn,
            "select revoked_at from channel_bindings where id=:id for update",
            {"id": existing["id"]},
        )
        if current and current["revoked_at"] is not None:
            await unbind(conn, existing["id"])
    await execute(
        conn,
        """merge into channel_bindings b using
        (select :account account,:chat chat_id from dual) s
        on (b.account=s.account and b.chat_id=s.chat_id)
        when matched then update set role=:role,chat_title=:title,language=:lang,
            revoked_at=null,deselected_at=null,deliverable=1,selected_at=systimestamp
        when not matched then insert(id,account,channel,chat_id,chat_title,role,language)
        values(:id,:account,:channel,:chat,:title,:role,:lang)""",
        {
            "id": new_id(),
            "account": account,
            "channel": channel,
            "chat": chat,
            "title": title or chat,
            "role": role,
            "lang": language,
        },
    )
    target = (await bindings(conn, account, chat))[0]
    await queue_selection(conn, target)
    return target


async def pairing_available(conn: Connection, code: str, account: str) -> bool:
    """Read-only hint; redeem must still validate and lock before consuming a code."""
    return (
        await one(
            conn,
            """select code_hash from channel_pairings
        where code_hash=:hash and account=:account and used_at is null
        and expires_at>systimestamp""",
            {"hash": digest(code), "account": account},
        )
        is not None
    )


async def redeem(
    conn: Connection, code: str, account: str, channel: str, event: Inbound
) -> Binding | None:
    row = await one(
        conn,
        """select * from channel_pairings
        where code_hash=:hash and account=:account and used_at is null
        and expires_at>systimestamp for update""",
        {"hash": digest(code), "account": account},
    )
    if row is None:
        return None
    await execute(
        conn,
        "update channel_pairings set used_at=systimestamp where code_hash=:hash",
        {"hash": row["code_hash"]},
    )
    result = await bind(
        conn, account, channel, event.chat, event.title, row["role"], event.language
    )
    await audit.append(
        conn,
        f"channel:{account}:{event.user or event.chat}",
        "channel.pair_redeem",
        target_kind="channel_binding",
        target_id=result.id,
        detail={
            "user": event.user or event.chat,
            "account": account,
            "chat_id": event.chat,
            "role": result.role,
        },
    )
    return result


async def patch(conn: Connection, identity: str, **fields: Any) -> Binding:
    allowed = {"role", "language", "thread_id", "model_profile", "deliverable", "active_job"}
    if fields.keys() - allowed:
        raise ValueError("Unsupported binding patch")
    if fields:
        await execute(
            conn,
            "update channel_bindings set "
            + ",".join(f"{key}=:{key}" for key in fields)
            + " where id=:id",
            {"id": identity, **fields},
        )
    return await binding(conn, identity)


async def select(conn: Connection, identity: str) -> Binding:
    await execute(
        conn,
        "update channel_bindings set selected_at=systimestamp,deselected_at=null where id=:id",
        {"id": identity},
    )
    target = await binding(conn, identity)
    await queue_selection(conn, target)
    return target


async def queue_selection(conn: Connection, target: Binding) -> None:
    """The local selection and its recoverable peer cleanup are one commit.

    Payload contains only this notebook's binding, never a peer notebook name.
    Binding IDs break equal-time ties consistently without storing a peer reference.
    """
    await jobs.enqueue(
        conn,
        "channel.deselect",
        {
            "binding_id": target.id,
            "account": target.account,
            "chat_id": target.chat_id,
            "selected_at": target.selected_at.isoformat(),
        },
        max_attempts=30,
        dedupe_key=f"channel.deselect:{target.id}:{target.selected_at.isoformat()}",
    )


async def deselect(
    conn: Connection,
    account: str,
    chat: str,
    *,
    before_or_at: datetime,
    winner_id: str = "",
) -> None:
    await execute(
        conn,
        """update channel_bindings set deselected_at=:at
        where account=:account and chat_id=:chat and revoked_at is null
        and (selected_at<:at or (selected_at=:at and id<:winner))
        and (deselected_at is null or deselected_at<:at)""",
        {"account": account, "chat": chat, "at": before_or_at, "winner": winner_id},
    )


async def unbind(conn: Connection, identity: str) -> Binding:
    # Match the notebook-before-binding order used by source capture and job cancellation.
    await one(conn, "select id from notebook for update")
    current = await one(
        conn, "select active_job from channel_bindings where id=:id for update", {"id": identity}
    )
    if current is None:
        raise KeyError(identity)
    await execute(
        conn,
        "update channel_bindings set revoked_at=systimestamp,"
        "deselected_at=coalesce(deselected_at,systimestamp),active_job=null where id=:id",
        {"id": identity},
    )
    if active_job := current["active_job"]:
        await jobs.cancel(conn, active_job)
        await execute(
            conn,
            """update channel_inbox set state='completed',response=:response
            where binding_id=:id and state<>'completed' and job_id=:job""",
            {"id": identity, "job": active_job, "response": {"cancelled": True, "parts": []}},
        )
    await execute(
        conn,
        """update channel_inbox i set state='completed',response=:response
        where i.binding_id=:id and i.state<>'completed' and i.job_id is not null
        and not exists (select 1 from jobs j where j.id=i.job_id
                        and j.state in ('queued','running'))""",
        {"id": identity, "response": {"cancelled": True, "parts": []}},
    )
    await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null where kind='channel.deliver'
        and state in ('queued','running') and dedupe_key in
          (select 'channel.deliver:' || id from channel_deliveries
           where binding_id=:id and state='pending')""",
        {"id": identity},
    )
    await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null where state in ('queued','running')
        and ((kind='channel.notify' and json_value(payload,'$.target')=:id)
             or (kind='channel.source_ready' and json_value(payload,'$.binding_id')=:id))""",
        {"id": identity},
    )
    await execute(
        conn,
        """update channel_deliveries set state='failed',last_error='binding_revoked',
        body=' ',context=JSON('{}'),retry_at=null where binding_id=:id and state='pending'""",
        {"id": identity},
    )
    return await binding(conn, identity)


async def receipt(conn: Connection, account: str, event: Inbound) -> dict[str, Any] | None:
    return await one(
        conn,
        """select * from channel_inbox
        where account=:account and chat_id=:chat and event_id=:event""",
        {"account": account, "chat": event.chat, "event": event.id},
    )


async def bound_receipt(conn: Connection, account: str, event: Inbound) -> dict[str, Any] | None:
    """Find a receipt even if its original chat binding has since been revoked."""
    row = await one(
        conn,
        """select f.closed as fence_closed, i.* from archive_fence f
        left join channel_inbox i
          on i.account=:account and i.chat_id=:chat and i.event_id=:event
        where f.singleton=1""",
        {"account": account, "chat": event.chat, "event": event.id},
    )
    return _peer_row(row)


async def inbox(conn: Connection, identity: str) -> dict[str, Any]:
    row = await one(conn, "select * from channel_inbox where id=:id", {"id": identity})
    if row is None:
        raise KeyError(identity)
    return row


async def lock_binding(conn: Connection, identity: str, *, selected: bool = True) -> Binding:
    row = await one(
        conn, "select * from channel_bindings where id=:id for update", {"id": identity}
    )
    if (
        row is None
        or row.get("revoked_at") is not None
        or (selected and row.get("deselected_at") is not None)
    ):
        raise BindingUnavailable("Channel binding is revoked or deselected")
    return Binding.model_validate(row)


async def accept(
    conn: Connection,
    target: Binding,
    event: Inbound,
    response: dict[str, Any] | None = None,
    *,
    require_selected: bool = True,
) -> dict[str, Any]:
    # Serializes concurrent redelivery and checks binding revocation and selection in transaction.
    # A previously accepted capture's continuation remains in its original notebook.
    await lock_binding(conn, target.id, selected=require_selected)
    old = await receipt(conn, target.account, event)
    if old:
        return old
    identity = new_id()
    job_id = None
    if not response:
        job = await jobs.enqueue(
            conn,
            "channel.inbound",
            {"inbox_id": identity},
            max_attempts=5,
            dedupe_key=f"channel.inbound:{identity}",
        )
        job_id = job.id
    event_dump = event.model_dump()
    resp_dump = response or {}
    state = "completed" if response else "queued"
    await execute(
        conn,
        """insert into channel_inbox
        (id,binding_id,account,chat_id,event_id,event,response,job_id,state)
        values(:id,:binding,:account,:chat,:event_id,:event,:response,:job,:state)""",
        {
            "id": identity,
            "binding": target.id,
            "account": target.account,
            "chat": event.chat,
            "event_id": event.id,
            "event": event_dump,
            "response": resp_dump,
            "job": job_id,
            "state": state,
        },
    )
    await execute(
        conn,
        "update channel_bindings set last_activity=systimestamp,deliverable=1 where id=:id",
        {"id": target.id},
    )
    return {
        "id": identity,
        "binding_id": target.id,
        "account": target.account,
        "chat_id": event.chat,
        "event_id": event.id,
        "event": event_dump,
        "response": resp_dump,
        "job_id": job_id,
        "state": state,
    }


async def save_response(
    conn: Connection, identity: str, response: dict[str, Any], *, completed: bool = False
) -> None:
    await execute(
        conn,
        "update channel_inbox set response=:response,state=:state where id=:id",
        {"id": identity, "response": response, "state": "completed" if completed else "running"},
    )


async def acquire_chat(conn: Connection, target: Binding, inbox_id: str, job_id: str) -> bool:
    await one(conn, "select id from channel_bindings where id=:id for update", {"id": target.id})
    # A final failure must not block all later messages; job lease owns the conversation.
    busy = await one(
        conn,
        """select i.id from channel_inbox i join jobs j on j.id=i.job_id
        where i.binding_id=:binding and i.id<:id and i.state<>'completed'
        and j.state in ('queued','running') fetch first 1 row only""",
        {"binding": target.id, "id": inbox_id},
    )
    if busy:
        return False
    await patch(conn, target.id, active_job=job_id)
    return True


async def clear_active_job(conn: Connection, identity: str, job_id: str | None) -> None:
    await execute(
        conn,
        "update channel_bindings set active_job=null where id=:id and active_job=:job",
        {"id": identity, "job": job_id},
    )


async def reconcile_inbox(conn: Connection, messages: dict[str, str], limit: int = 100) -> int:
    abandoned = await rows(
        conn,
        """select i.id,i.binding_id,i.event_id,i.chat_id,i.response,i.job_id,b.language
        from channel_inbox i join channel_bindings b on b.id=i.binding_id
        where i.state<>'completed' and not exists
          (select 1 from jobs j where j.id=i.job_id and j.state in ('queued','running'))
        and rownum<=:n for update of i.state skip locked""",
        {"n": limit},
    )
    if not abandoned:
        return 0
    deliveries, job_rows, receipts, bindings_to_clear = [], [], [], []
    for item in abandoned:
        # Inbox rows are already locked; never wait for a binding held by revocation.
        locked = await one(
            conn,
            "select id,revoked_at from channel_bindings where id=:id for update skip locked",
            {"id": item["binding_id"]},
        )
        if locked is None:
            continue
        if locked["revoked_at"] is not None:
            receipts.append({"id": item["id"], "response": {"cancelled": True, "parts": []}})
            bindings_to_clear.append({"id": item["binding_id"], "job": item["job_id"]})
            continue
        identity = new_id()
        body = messages[item["language"]]
        event = Inbound(id=item["event_id"], chat=item["chat_id"], language=item["language"])
        context: dict[str, Any] = {"event": event.model_dump(), "suggestions": []}
        if preview := item["response"].get("preview_id"):
            context["edit_id"] = preview
        deliveries.append(
            {
                "id": identity,
                "key": f"{item['id']}:0",
                "binding": item["binding_id"],
                "body": body,
                "context": context,
            }
        )
        job_rows.append(
            {
                "id": new_id(),
                "payload": {"delivery_id": identity},
                "key": f"channel.deliver:{identity}",
            }
        )
        receipts.append(
            {"id": item["id"], "response": {"parts": [body], "error": "channel_processing_failed"}}
        )
        bindings_to_clear.append({"id": item["binding_id"], "job": item["job_id"]})
    await executemany(
        conn,
        """insert into channel_deliveries(id,delivery_key,binding_id,kind,body,context)
        values(:id,:key,:binding,'reply',:body,:context)""",
        deliveries,
        {"body": oracledb.DB_TYPE_CLOB, "context": oracledb.DB_TYPE_JSON},
    )
    await executemany(
        conn,
        """insert into jobs(id,kind,payload,max_attempts,dedupe_key)
        values(:id,'channel.deliver',:payload,12,:key)""",
        job_rows,
        {"payload": oracledb.DB_TYPE_JSON},
    )
    await executemany(
        conn,
        "update channel_inbox set state='completed',response=:response where id=:id",
        receipts,
        {"response": oracledb.DB_TYPE_JSON},
    )
    await executemany(
        conn,
        "update channel_bindings set active_job=null where id=:id and active_job=:job",
        bindings_to_clear,
    )
    if job_rows:
        events.queued(conn)
    return len(receipts)


async def reconcile_deliveries(conn: Connection, limit: int = 100) -> int:
    return await execute(
        conn,
        """update channel_deliveries d set state='failed',last_error='delivery_job_ended',
        body=' ',context=JSON('{}'),retry_at=null
        where d.state='pending' and rownum<=:n and not exists
          (select 1 from jobs j where j.kind='channel.deliver'
           and j.dedupe_key='channel.deliver:' || d.id and j.state in ('queued','running'))""",
        {"n": limit},
    )


async def stop(conn: Connection, target: Binding) -> None:
    row = await one(
        conn, "select * from channel_bindings where id=:id for update", {"id": target.id}
    )
    if row is None or row.get("revoked_at") is not None or row.get("deselected_at") is not None:
        raise KeyError("Channel binding is revoked or deselected")
    target = Binding.model_validate(row)
    head_row: dict[str, Any] | None = None
    if target.active_job:
        head_row = await one(
            conn,
            """select id, job_id, response from channel_inbox
            where binding_id=:binding and job_id=:job and state<>'completed'
            fetch first 1 row only""",
            {"binding": target.id, "job": target.active_job},
        )
    if head_row is None:
        head_row = await one(
            conn,
            """select id, job_id, response from channel_inbox
            where binding_id=:binding and state<>'completed'
            order by id asc fetch first 1 row only""",
            {"binding": target.id},
        )
    job_ids = {
        jid for jid in (target.active_job, head_row.get("job_id") if head_row else None) if jid
    }
    for jid in job_ids:
        await jobs.cancel(conn, jid)
    partial_text = ""
    if head_row:
        resp = head_row.get("response") or {}
        if isinstance(resp, dict):
            partial_text = str(resp.get("partial") or "")
        await execute(
            conn,
            "update channel_inbox set state='completed', response=:response where id=:id",
            {"id": head_row["id"], "response": {"cancelled": True, "parts": []}},
        )
    if target.thread_id:
        if partial_text:
            await execute(
                conn,
                """update messages set status='cancelled', content=:partial
                where thread_id=:thread and status='streaming'
                  and (content is null or dbms_lob.getlength(content)=0)""",
                {"thread": target.thread_id, "partial": partial_text},
            )
        await execute(
            conn,
            "update messages set status='cancelled' where thread_id=:thread and status='streaming'",
            {"thread": target.thread_id},
        )
    await patch(conn, target.id, active_job=None)


async def delivery(conn: Connection, identity: str) -> dict[str, Any]:
    row = await one(conn, "select * from channel_deliveries where id=:id", {"id": identity})
    if row is None:
        raise KeyError(identity)
    if row["retry_at"] is not None and row["retry_at"].tzinfo is None:
        row["retry_at"] = row["retry_at"].replace(tzinfo=UTC)
    return row


async def delivery_job_active(conn: Connection, delivery_id: str) -> bool:
    row = await one(
        conn,
        """select id from jobs
        where dedupe_key = :key and state in ('queued', 'running')
        fetch first 1 row only""",
        {"key": f"channel.deliver:{delivery_id}"},
    )
    return row is not None


async def queue_delivery(
    conn: Connection, target: Binding, key: str, text: str, kind: str, context: dict[str, Any]
) -> str:
    await lock_binding(conn, target.id, selected=False)
    old = await one(conn, "select id from channel_deliveries where delivery_key=:key", {"key": key})
    if old:
        return old["id"]
    identity = new_id()
    await execute(
        conn,
        """insert into channel_deliveries(id,delivery_key,binding_id,kind,body,context)
        values(:id,:key,:binding,:kind,:body,:context)""",
        {
            "id": identity,
            "key": key,
            "binding": target.id,
            "kind": kind,
            "body": text,
            "context": context,
        },
    )
    await jobs.enqueue(
        conn,
        "channel.deliver",
        {"delivery_id": identity},
        max_attempts=12,
        dedupe_key=f"channel.deliver:{identity}",
    )
    return identity


async def delivery_result(
    conn: Connection,
    identity: str,
    *,
    remote_id: str | None = None,
    error: str | None = None,
    permanent: bool = False,
    retry_after: float = 0,
) -> None:
    terminal = permanent or not error
    if terminal:
        await execute(
            conn,
            """update channel_deliveries set state=:state,remote_id=:remote,
            body=' ',context=JSON('{}'),
            attempts=attempts+1,last_error=:error,retry_at=:retry,delivered_at=:sent
            where id=:id and (state='pending' or :sent is not null)""",
            {
                "id": identity,
                "state": "failed" if permanent else "sent",
                "remote": remote_id,
                "error": error,
                "retry": None,
                "sent": None if error else now(),
            },
        )
    else:
        await execute(
            conn,
            """update channel_deliveries set state='pending',remote_id=:remote,
            attempts=attempts+1,last_error=:error,retry_at=:retry,delivered_at=null
            where id=:id and state='pending'""",
            {
                "id": identity,
                "remote": remote_id,
                "error": error,
                "retry": now() + timedelta(seconds=retry_after),
            },
        )


async def latest_message_id(conn: Connection, thread_id: str) -> str:
    row = await one(
        conn,
        "select id from messages where thread_id=:thread order by id desc fetch first 1 row only",
        {"thread": thread_id},
    )
    return row["id"] if row else ""


async def exchange_assistant_id(
    conn: Connection, thread_id: str, after_id: str | None
) -> str | None:
    row = await one(
        conn,
        """select id from messages
        where thread_id=:thread and (:after is null or id>:after) and role='assistant'
        order by id desc fetch first 1 row only""",
        {"thread": thread_id, "after": after_id or None},
    )
    return row["id"] if row else None


async def latest_digest(conn: Connection) -> dict[str, Any] | None:
    row = await one(
        conn,
        """select payload from channel_notifications where kind='digest'
        order by created_at desc fetch first 1 row only""",
    )
    if row is None:
        return None
    return row["payload"]


async def notification(conn: Connection, identity: str, payload: dict[str, Any]) -> None:
    await execute(
        conn,
        """merge into channel_notifications n using (select :id id from dual) s
        on (n.id=s.id) when not matched then insert(id,kind,payload) values(:id,:kind,:payload)""",
        {"id": identity, "kind": payload["kind"], "payload": payload},
    )


async def pending(conn: Connection, identity: str) -> bool:
    return bool(
        await one(
            conn,
            """select i.id from channel_inbox i join jobs j on j.id=i.job_id
        where i.binding_id=:id and i.state<>'completed' and j.state in ('queued','running')
        fetch first 1 row only""",
            {"id": identity},
        )
    )


async def suggestions(conn: Connection, identity: str, inbox_id: str | None = None) -> list[str]:
    if inbox_id:
        row = await one(
            conn,
            "select response from channel_inbox where binding_id=:id and id=:inbox",
            {"id": identity, "inbox": inbox_id},
        )
        return row["response"].get("suggestions", []) if row else []
    row = await one(
        conn,
        """select response from channel_inbox where binding_id=:id
        and json_exists(response, '$.suggestions[0]') order by id desc fetch first 1 row only""",
        {"id": identity},
    )
    return row["response"].get("suggestions", []) if row else []


async def prune(
    conn: Connection, *, retention_days: int = 30, batch_size: int = 500
) -> dict[str, int]:
    """Prune expired channel rows in bounded batches without stripping active inbox events."""
    deliv_deleted = await execute(
        conn,
        """delete from channel_deliveries
        where state in ('sent','failed')
          and created_at < systimestamp - numtodsinterval(:days, 'DAY')
          and rownum <= :batch""",
        {"days": retention_days, "batch": batch_size},
    )
    inbox_deleted = await execute(
        conn,
        """delete from channel_inbox
        where created_at < systimestamp - numtodsinterval(:days, 'DAY')
          and (
              state = 'completed'
              or job_id is null
              or not exists (
                  select 1 from jobs j
                  where j.id = channel_inbox.job_id and j.state in ('queued', 'running')
              )
          )
          and not exists (
              select 1 from jobs j
              where j.kind = 'channel.source_ready'
                and j.state in ('queued', 'running')
                and j.dedupe_key = 'channel.source_ready:' || channel_inbox.id
          )
          and rownum <= :batch""",
        {"days": retention_days, "batch": batch_size},
    )
    notif_deleted = await execute(
        conn,
        """delete from channel_notifications
        where (
            (kind <> 'digest' and created_at < systimestamp - numtodsinterval(:days, 'DAY'))
            or (
                kind = 'digest'
                and created_at < systimestamp - numtodsinterval(:days, 'DAY')
                and id <> (
                    select id from channel_notifications
                    where kind = 'digest'
                    order by created_at desc, id desc
                    fetch first 1 row only
                )
            )
        ) and rownum <= :batch""",
        {"days": retention_days, "batch": batch_size},
    )
    pairings_deleted = await execute(
        conn,
        """delete from channel_pairings
        where expires_at < systimestamp - numtodsinterval(:days, 'DAY')
          and rownum <= :batch""",
        {"days": retention_days, "batch": batch_size},
    )
    return {
        "deliveries_deleted": deliv_deleted,
        "inbox_deleted": inbox_deleted,
        "inbox_compacted": 0,
        "notifications_deleted": notif_deleted,
        "pairings_deleted": pairings_deleted,
    }


async def source_states(conn: Connection, identities: list[str]) -> list[dict[str, Any]]:
    import json

    return await rows(
        conn,
        """select s.id,s.title,s.status,j.state job_state from sources s
        left join jobs j on j.id=s.latest_ingest_job where s.id in
        (select id from json_table(:ids, '$[*]' columns(id varchar2(26) path '$')))""",
        {"ids": json.dumps(identities)},
    )
