"""Oracle half of the restore fence; all locks are transaction scoped."""

from typing import Any, cast

from glm.db.sql import Connection, error_code, execute, one


async def initialize_session(conn: Connection) -> tuple[str | None, str | None]:
    """Capture admission and the notebook id in the one physical-session round trip."""
    with conn.cursor() as cursor:
        generation = cursor.var(str, size=32)
        notebook_id = cursor.var(str, size=26)
        await cursor.execute(
            """begin
              execute immediate 'alter session set time_zone=''+00:00''';
              begin
                execute immediate 'select generation from archive_fence where singleton=1'
                  into :generation;
              exception when others then
                if sqlcode in (-942, 100) then :generation := null; else raise; end if;
              end;
              begin
                execute immediate 'select id from notebook' into :notebook_id;
              exception when others then
                if sqlcode in (-942, 100) then :notebook_id := null; else raise; end if;
              end;
            end;""",
            {"generation": generation, "notebook_id": notebook_id},
        )
        return generation.getvalue(), notebook_id.getvalue()


async def generation(conn: Connection) -> str | None:
    try:
        row = await one(conn, "select generation from archive_fence where singleton=1")
    except Exception as exc:
        if error_code(exc) == 942:  # Bootstrap before migration 091.
            return None
        raise
    return str(row["generation"]) if row else None


async def restore_id(conn: Connection) -> str | None:
    try:
        row = await one(conn, "select restore_id from archive_fence where singleton=1")
    except Exception as exc:
        if error_code(exc) in (904, 942):  # Bootstrap before migration 091 or 100.
            return None
        raise
    return str(row["restore_id"]) if row and row["restore_id"] is not None else None


async def shared(conn: Connection) -> bool:
    """Hold off a new restore until this transaction ends, if the fence exists."""
    try:
        await execute(conn, "lock table archive_fence in share mode wait 10")
    except Exception as exc:
        if error_code(exc) != 942:  # An uninitialized or pre-fence schema.
            raise
        return False
    return True


async def readable(conn: Connection) -> bool:
    """Check admission and hold off a new restore until this transaction ends."""
    # close/reopen changes this flag atomically with setting/clearing the mark.
    # Readiness can run before authentication; it must not fetch restore details.
    # This block is itself admission, not a write requiring generation validation.
    guarded = cast(Any, conn)
    checking = getattr(guarded, "_archive_checking", False)
    guarded._archive_checking = True
    try:
        # A table lock does not hold up a plain read. A closed fence is not readable
        # and takes no share lock; an open one is locked and read again, so a restore
        # that closes the fence in between is still seen.
        try:
            row = await one(conn, "select closed from archive_fence where singleton=1")
        except Exception as exc:
            if error_code(exc) != 942:  # An uninitialized or pre-fence schema.
                raise
            return True
        if row is None or row["closed"] != 0:
            return False
        with conn.cursor() as cursor:
            closed = cursor.var(int)
            await cursor.execute(
                """begin
                  execute immediate 'lock table archive_fence in share mode wait 10';
                  begin
                    execute immediate 'select closed from archive_fence where singleton=1'
                      into :closed;
                  exception when no_data_found then :closed := null;
                  end;
                end;""",
                {"closed": closed},
            )
            return closed.getvalue() == 0
    except Exception as exc:
        if error_code(exc) != 942:  # An uninitialized or pre-fence schema.
            raise
        return True
    finally:
        guarded._archive_checking = checking


async def enter(conn: Connection, expected: str | None) -> None:
    await execute(
        conn,
        """declare g varchar2(32); c number;
    begin
      lock table archive_fence in share mode;
      select generation,closed into g,c from archive_fence where singleton=1;
      if :expected is null or g <> :expected or c <> 0 then
        raise_application_error(-20091, 'Notebook restore invalidated this operation; retry it');
      end if;
    end;""",
        {"expected": expected},
    )


async def close(conn: Connection) -> None:
    # WAIT is bounded. Existing short transactions finish before the generation changes.
    await exclusive(conn)
    with conn.cursor() as cursor:
        value = cursor.var(str, size=32)
        await cursor.execute(
            "update archive_fence set generation=rawtohex(sys_guid()),closed=1 "
            "returning generation into :generation",
            {"generation": value},
        )
        if observe := getattr(conn, "_archive_observe", None):
            observe(value.getvalue()[0])


async def exclusive(conn: Connection, *, nowait: bool = False) -> None:
    from glm.archive.errors import NotPrepared

    # WAIT is not a bind position. The two statements are fixed; nowait is the caller's flag.
    sql = (
        "lock table archive_fence in exclusive mode nowait"
        if nowait
        else "lock table archive_fence in exclusive mode wait 10"
    )
    try:
        await execute(conn, sql)
    except Exception as exc:
        if error_code(exc) == 54:
            raise NotPrepared(
                "Another session is writing to this notebook. Wait for it to finish, then retry."
            ) from exc
        raise


async def reopen(conn: Connection, *, restore_id: str | None = None) -> None:
    if restore_id is not None:
        await execute(
            conn,
            "update archive_fence set closed=0,restore_id=:restore_id",
            {"restore_id": restore_id},
        )
    else:
        await execute(conn, "update archive_fence set closed=0")
