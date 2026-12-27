"""SQL for notebook archives: dictionary walk, snapshot reads, bulk loads and the restore mark.

Nothing read from an archive is ever executed as SQL: table and column names are validated
identifiers that must exist in the target's own dictionary, and every value is a bind.
"""

import asyncio
import codecs
import hashlib
import json
import re
import sys
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import oracledb

from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, error_code, execute, identifier, json_numbers, one, rows

DATE_FORMAT = 'SYYYY-MM-DD"T"HH24:MI:SS'
TIMESTAMP_FORMAT = 'SYYYY-MM-DD"T"HH24:MI:SS.FF9'
TIMESTAMP_TZ_FORMAT = 'SYYYY-MM-DD"T"HH24:MI:SS.FF9 TZR TZD'
MARK_TABLE = "ARCHIVE_RESTORE"
CLOCK_TABLE = "ARCHIVE_CLOCK"
SENTINEL = "restore-in-progress".ljust(64, "-")
JOURNAL_TABLES = frozenset({"SCHEMA_MIGRATIONS", "SCHEMA_MIGRATION_STEPS"})
# Jobs of this kind refer to channel rows a credential-free archive leaves out.
# ``instr`` keeps the dot literal; LIKE would treat an underscore as one character.
CHANNEL_JOB_PREFIX = "channel."
CHANNEL_JOB_KEEP = "instr(kind,:channel_prefix)<>1"
CHANNEL_JOB_BINDS = {"channel_prefix": CHANNEL_JOB_PREFIX}
# Flashback errors meaning the snapshot cannot be reconstructed.
SNAPSHOT_ERRORS = frozenset({1555, 8180, 8181, 1466, 8176, 30052})
FLASHBACK_RETRY_DELAYS = (0.0, 0.1, 0.3, 0.6)


@dataclass
class Calls:
    """Counts database calls (statements, LOB reads/writes, fetch round trips)."""

    statements: int = 0
    lob_calls: int = 0
    fetches: int = 0
    commits: int = 0
    flashback_retries: int = 0

    @property
    def total(self) -> int:
        return self.statements + self.lob_calls + self.fetches + self.commits

    def as_dict(self) -> dict[str, int]:
        return {
            "statements": self.statements,
            "lob_calls": self.lob_calls,
            "fetches": self.fetches,
            "commits": self.commits,
            "flashback_retries": self.flashback_retries,
            "total": self.total,
        }


_flashback_calls: ContextVar[Calls | None] = ContextVar("archive_flashback_calls", default=None)


@contextmanager
def count_flashback_calls(calls: Calls) -> Iterator[None]:
    """Count header/acquisition reads without changing the shared repository interfaces.

    Scope this to acquisition, never across an export stream's yield to its caller.
    """
    token = _flashback_calls.set(calls)
    try:
        yield
    finally:
        _flashback_calls.reset(token)


async def execute_as_of(
    cursor: oracledb.AsyncCursor, sql: str, binds: dict[str, Any], calls: Calls | None = None
) -> None:
    """Retry only ORA-01466 from execute, with identical SQL/binds; never retry a fetch."""
    calls = calls or _flashback_calls.get()
    for attempt in range(len(FLASHBACK_RETRY_DELAYS) + 1):
        if attempt:
            delay = FLASHBACK_RETRY_DELAYS[attempt - 1]
            if delay:
                await asyncio.sleep(delay)
        if calls is not None:
            calls.statements += 1
            calls.flashback_retries += bool(attempt)
        try:
            await cursor.execute(sql, binds)
            return
        except oracledb.Error as exc:
            if error_code(exc) != 1466 or attempt == len(FLASHBACK_RETRY_DELAYS):
                raise


async def _rows_as_of(
    conn: Connection, sql: str, scn: int, binds: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    payload = dict(binds or {})
    payload["scn"] = scn
    with conn.cursor() as cursor:
        await execute_as_of(cursor, sql, payload)
        names = [col.name.lower() for col in cursor.description or []]
        return [
            dict(zip(names, (json_numbers(v) for v in row), strict=True))
            for row in await cursor.fetchall()
        ]


@asynccontextmanager
async def session(
    registry: DatabaseRegistry, slug: str, *, call_timeout: float
) -> AsyncIterator[Connection]:
    """A pooled session with a long call timeout whose release survives task cancellation."""
    async with registry.connection(slug) as conn:
        conn.call_timeout = int(call_timeout * 1000)
        yield conn


# -- dictionary -------------------------------------------------------------------------------


@dataclass
class ColumnDef:
    name: str
    data_type: str
    nullable: bool
    comment: str = ""
    identity: str | None = None
    length: int | None = None
    precision: int | None = None
    scale: int | None = None


@dataclass
class TableDef:
    name: str
    comment: str = ""
    columns: list[ColumnDef] = field(default_factory=list)
    # (constraint name, parent table) for each foreign key whose parent is also listed.
    parents: list[tuple[str, str]] = field(default_factory=list)
    has_singleton: bool = False
    object_id: int | None = None


def _mining_model_table(name: str, models: set[str]) -> bool:
    """A DM$ table Oracle keeps for an in-database mining model.

    SYS.MODELTAB$ is the dictionary link and is not readable by the notebook user.
    The table is named ``DM$``, a short type code, and a name from USER_MINING_MODELS.
    """
    if not name.startswith("DM$"):
        return False
    body = name[3:]
    for model in models:
        if not body.endswith(model):
            continue
        code = body[: len(body) - len(model)]
        if 0 < len(code) <= 4 and code.isalnum():
            return True
    return False


# Export classification and retained-bytes share this. ``base_table`` is the indexed table.
_VECTOR_AUX_SQL = """
select t.table_name, i.table_name base_table
from user_tables t
join user_indexes i on i.index_type='VECTOR'
join user_objects ti
  on ti.object_name=i.table_name and ti.object_type='TABLE'
join user_objects ii
  on ii.object_name=i.index_name and ii.object_type='INDEX'
where t.table_name like 'VECTOR$%'
  and instr(t.table_name, '$' || ti.object_id || '_' || ii.object_id || '_')>0
"""


async def _vector_index_tables(conn: Connection) -> set[str]:
    """Auxiliary tables Oracle keeps for a vector index.

    ``USER_VECTOR_INDEXES`` does not exist here. Oracle cuts a long index name inside
    the 128-byte auxiliary table name, so the index name is not compared. A table is
    an auxiliary of a vector index when its name starts with ``VECTOR$`` and carries
    ``$<table object id>_<index object id>_`` for a vector index of this schema, both
    ids from ``USER_OBJECTS``.
    """
    found = await rows(conn, f"select table_name from ({_VECTOR_AUX_SQL})")
    return {row["table_name"] for row in found}


async def dictionary(conn: Connection) -> dict[str, TableDef]:
    """Every table this schema owns that holds data, with columns and foreign keys.

    Database-maintained and nonpersistent tables are recognised by dictionary properties.
    DM$ tables of an in-database mining model belong to that model and are left out with it.
    Vector-index auxiliary tables are left out with their index.
    Refuse an unclassifiable or unrepresentable table instead of silently omitting its data.
    """
    from glm.archive.errors import SchemaMismatch

    models = {
        row["model_name"] for row in await rows(conn, "select model_name from user_mining_models")
    }
    vector_aux = await _vector_index_tables(conn)
    tables = await rows(
        conn,
        """select t.table_name,c.comments,o.object_id,o.oracle_maintained,
        t.secondary,t.nested,t.temporary,t.dropped,t.iot_type,
        case when exists (select 1 from user_external_tables e
                          where e.table_name=t.table_name) then 1 else 0 end is_external,
        case when exists (select 1 from user_mviews m
                          where m.container_name=t.table_name) then 1 else 0 end is_mview,
        case when exists (select 1 from user_mview_logs l
                          where l.log_table=t.table_name) then 1 else 0 end is_mview_log
        from user_tables t
        left join user_objects o on o.object_name=t.table_name and o.object_type='TABLE'
        left join user_tab_comments c on c.table_name=t.table_name
        order by t.table_name""",
    )
    result: dict[str, TableDef] = {}
    for row in tables:
        name = row["table_name"]
        if (
            row["secondary"] == "Y"
            or row["nested"] == "YES"
            or row["temporary"] == "Y"
            or row["dropped"] == "YES"
            or row["iot_type"] in {"IOT_OVERFLOW", "IOT_MAPPING"}
            or row["oracle_maintained"] == "Y"
            or row["is_external"]
            or row["is_mview"]
            or row["is_mview_log"]
            or _mining_model_table(name, models)
            or name in vector_aux
        ):
            continue
        if (
            row["secondary"] != "N"
            or row["nested"] != "NO"
            or row["temporary"] != "N"
            or row["dropped"] != "NO"
            or row["iot_type"] not in {None, "IOT"}
            or row["oracle_maintained"] != "N"
            or row["object_id"] is None
            or not _plain_identifier(name)
        ):
            raise SchemaMismatch(
                f"Table {name!r} cannot be classified or represented in an archive. "
                "Rename or remove it before exporting."
            )
        result[name] = TableDef(name, row["comments"] or "", object_id=row["object_id"])
    columns = await rows(
        conn,
        """select c.table_name,c.column_name,c.data_type,c.nullable,c.data_length,
        c.data_precision,c.data_scale,c.char_length,m.comments,i.generation_type
        from user_tab_cols c
        left join user_col_comments m on m.table_name=c.table_name and m.column_name=c.column_name
        left join user_tab_identity_cols i
          on i.table_name=c.table_name and i.column_name=c.column_name
        where c.user_generated='YES' and c.virtual_column='NO'
        order by c.table_name,c.internal_column_id""",
    )
    for row in columns:
        table = result.get(row["table_name"])
        if table is None:
            continue
        table.columns.append(
            ColumnDef(
                name=row["column_name"],
                data_type=row["data_type"],
                nullable=row["nullable"] == "Y",
                comment=row["comments"] or "",
                identity=row["generation_type"],
                length=row["char_length"] or row["data_length"],
                precision=row["data_precision"],
                scale=row["data_scale"],
            )
        )
        if row["column_name"] == "SINGLETON":
            table.has_singleton = True
    # A feature may name its singleton key ID (or anything else). Infer this from
    # enforced schema constraints, never from a table-name list or today's row count.
    checks = await rows(
        conn,
        """select p.table_name,k.column_name,c.search_condition_vc condition
        from user_constraints p
        join user_cons_columns k on k.constraint_name=p.constraint_name and k.position=1
        join user_constraints c on c.table_name=p.table_name and c.constraint_type='C'
        where p.constraint_type='P' and p.status='ENABLED' and p.validated='VALIDATED'
        and c.status='ENABLED' and c.validated='VALIDATED'
        and not exists (select 1 from user_cons_columns more
                        where more.constraint_name=p.constraint_name and more.position>1)""",
    )
    for row in checks:
        table = result.get(row["table_name"])
        if table is None or table.has_singleton:
            continue
        column = next((c for c in table.columns if c.name == row["column_name"]), None)
        if (
            column is not None
            and column.data_type in {"NUMBER", "FLOAT"}
            and _fixed_numeric_key(row["condition"] or "", column.name)
        ):
            table.has_singleton = True
    foreign = await rows(
        conn,
        """select c.constraint_name,c.table_name,p.table_name parent from user_constraints c
        join user_constraints p on p.constraint_name=c.r_constraint_name and p.owner=c.r_owner
        where c.constraint_type='R' order by c.table_name,c.constraint_name""",
    )
    for row in foreign:
        if row["table_name"] in result and row["parent"] in result:
            result[row["table_name"]].parents.append((row["constraint_name"], row["parent"]))
    return result


def _fixed_numeric_key(condition: str, column: str) -> bool:
    """Recognize a numeric key constrained to one literal, in either equality order.

    Other expressions require the explicit seed marker. In particular, a comparison
    with a different column, an inequality, an OR, or a disabled/unvalidated constraint
    must not turn user data into an apparently empty notebook. Restricting the key type
    to NUMBER/FLOAT avoids VARCHAR-to-number coercion admitting many distinct keys.
    """
    expression = re.sub(r"[\s()]", "", condition)
    unquoted = rf"(?i:{re.escape(column)})" if column == column.upper() else r"(?!)"
    key = rf'(?:{unquoted}|"{re.escape(column)}")'
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    return re.fullmatch(rf"(?:{key}={number}|{number}={key})", expression) is not None


def _plain_identifier(name: str) -> bool:
    try:
        return identifier(name) == name
    except ValueError:
        return False


async def journal(conn: Connection, scn: int | None = None) -> list[dict[str, Any]]:
    flashback = " as of scn :scn" if scn is not None else ""
    sql = f"select version,name,checksum from schema_migrations{flashback} order by version"
    return await _rows_as_of(conn, sql, scn) if scn is not None else await rows(conn, sql)


async def notebook_row(conn: Connection, scn: int | None = None) -> dict[str, Any] | None:
    if scn is not None:
        found = await _rows_as_of(
            conn, "select id,title,created_at from notebook as of scn :scn", scn
        )
        return found[0] if found else None
    return await one(conn, "select id,title from notebook")


async def embedding_sets(conn: Connection, scn: int | None = None) -> list[dict[str, Any]]:
    flashback = " as of scn :scn" if scn is not None else ""
    sql = f"""select id,provider,model,dims,params,table_name,is_active,lifecycle
        from embedding_sets{flashback} order by id"""
    return await _rows_as_of(conn, sql, scn) if scn is not None else await rows(conn, sql)


async def delete_from_tables(conn: Connection, tables: Sequence[str]) -> int:
    for name in tables:
        await execute(conn, f"delete from {identifier(name)}")
    return len(tables)


async def has_table(conn: Connection, name: str) -> bool:
    return bool(
        await one(conn, "select 1 n from user_tables where table_name=:t", {"t": identifier(name)})
    )


async def require_quiet_target(conn: Connection, tables: Sequence[str]) -> None:
    """Reject active DML before any destructive DDL; names come from the target catalog."""
    from glm.archive.errors import NotPrepared

    try:
        for name in sorted(tables):
            await execute(conn, f"lock table {identifier(name)} in exclusive mode nowait")
    except oracledb.Error as exc:
        if error_code(exc) == 54:
            raise NotPrepared(
                "Another session is writing to this notebook. Stop writers, clear the intact "
                "restore mark with glm archive restore-clear, then retry."
            ) from exc
        raise
    finally:
        await conn.rollback()


# -- snapshot ---------------------------------------------------------------------------------


async def snapshot(conn: Connection, *, deadline: float = 15.0) -> tuple[int, Any]:
    """Commit a tick on the clock row and return its commit SCN and time.

    Flashback refuses tables whose definition changed after the SCN's mapped time (the
    mapping is about three seconds coarse), so after recent DDL this waits, retaking the SCN,
    until the SCN's time is past the newest table DDL. Even then Oracle can spuriously refuse
    a table's first read; execute_as_of retries that statement at the same SCN.
    """
    loop = asyncio.get_running_loop()
    stop = loop.time() + deadline
    while True:
        await execute(conn, f"update {CLOCK_TABLE} set tick=tick+1 where singleton=1")
        await conn.commit()
        row = await one(
            conn,
            f"""select ora_rowscn scn, scn_to_timestamp(ora_rowscn) at,
            case when scn_to_timestamp(ora_rowscn) > (
              select cast(max(last_ddl_time) as timestamp) + interval '1' second
              from user_objects where object_type='TABLE'
            ) then 1 else 0 end settled
            from {CLOCK_TABLE} where singleton=1""",
        )
        if row is None:
            raise LookupError("The archive clock row is missing; run glm db migrate")
        if row["settled"] or loop.time() > stop:
            return int(row["scn"]), row["at"]
        await asyncio.sleep(0.5)


def snapshot_lost(exc: BaseException) -> bool:
    return isinstance(exc, oracledb.Error) and error_code(exc) in SNAPSHOT_ERRORS


# -- reading ----------------------------------------------------------------------------------


@dataclass
class ReadColumn:
    name: str
    kind: str
    redacted: bool = False


async def readable_as_of(
    conn: Connection, tables: Sequence[tuple[str, Sequence[ReadColumn]]], scn: int, calls: Calls
) -> bool:
    """Whether every table can be read AS OF ``scn`` (fetches at most one row of each).

    Oracle refuses a flashback read (ORA-01466) of a table whose definition — or whose storage,
    for instance a segment created by the first insert into a new table — is newer than the
    SCN's mapped time, which is only about three seconds precise. A first read can also be
    spuriously refused: retry its execute at the same SCN before giving up on this snapshot,
    and continue probing the remaining tables if it succeeds.
    """
    for table, columns in tables:
        try:
            async for _ in read_table(
                conn, table, columns, scn=scn, inline_limit=1024, fetch_rows=1, calls=calls
            ):
                break
        except oracledb.Error as exc:
            if error_code(exc) == 1466:
                return False
            raise
    return True


def _select_items(columns: Sequence[ReadColumn]) -> list[str]:
    items: list[str] = []
    for index, column in enumerate(columns):
        name = identifier(column.name)
        if column.redacted:
            items.append(f"null C{index}")
        elif column.kind in ("clob", "blob"):
            items.append(f"dbms_lob.getlength({name}) L{index}")
            items.append(f"case when dbms_lob.getlength({name})<=:lim then {name} end I{index}")
            items.append(f"case when dbms_lob.getlength({name})>:lim then {name} end B{index}")
        elif column.kind == "json":
            items.append(f"json_serialize({name} returning clob) C{index}")
        elif column.kind == "date":
            items.append(f"to_char({name},'{DATE_FORMAT}') C{index}")
        elif column.kind in ("timestamp", "timestamp_ltz"):
            items.append(f"to_char({name},'{TIMESTAMP_FORMAT}') C{index}")
        elif column.kind == "timestamp_tz":
            items.append(f"to_char({name},'{TIMESTAMP_TZ_FORMAT}') C{index}")
        else:
            items.append(f"{name} C{index}")
    return items


def _output_type(cursor: oracledb.AsyncCursor, metadata: Any) -> Any:
    if metadata.name.startswith("B") and metadata.type_code in (
        oracledb.DB_TYPE_CLOB,
        oracledb.DB_TYPE_NCLOB,
        oracledb.DB_TYPE_BLOB,
    ):
        return cursor.var(metadata.type_code, arraysize=cursor.arraysize)
    if metadata.type_code == oracledb.DB_TYPE_NUMBER:
        return cursor.var(Decimal, arraysize=cursor.arraysize)
    return None


def _assemble(columns: Sequence[ReadColumn], raw: Sequence[Any]) -> list[Any]:
    values: list[Any] = []
    pos = 0
    for column in columns:
        if column.kind in ("clob", "blob") and not column.redacted:
            length, inline, locator = raw[pos], raw[pos + 1], raw[pos + 2]
            pos += 3
            if length is None:
                values.append(None)
            elif inline is not None:
                values.append(inline)
            elif length == 0:
                values.append("" if column.kind == "clob" else b"")
            else:
                values.append(locator)
        else:
            values.append(raw[pos])
            pos += 1
    return values


async def read_table(
    conn: Connection,
    table: str,
    columns: Sequence[ReadColumn],
    *,
    scn: int | None,
    inline_limit: int,
    fetch_rows: int,
    calls: Calls,
    where: str | None = None,
    where_binds: dict[str, Any] | None = None,
) -> AsyncIterator[list[Any]]:
    """Rows as lists; large objects above ``inline_limit`` come back as LOB locators.

    With ``scn`` the rows are read AS OF that SCN (a flashback query: no transaction stays open).
    Read every yielded locator with ``lob_chunks`` before advancing.
    ``where`` is a fixed predicate with binds, never a value taken from the archive.
    """
    items = _select_items(columns)
    sql = f"select {','.join(items) or 'null'} from {identifier(table)}"
    binds: dict[str, Any] = {}
    if any(c.kind in ("clob", "blob") and not c.redacted for c in columns):
        binds["lim"] = inline_limit
    if scn is not None:
        sql += " as of scn :scn"
        binds["scn"] = scn
    if where:
        sql += f" where {where}"
        binds.update(where_binds or {})
    with conn.cursor() as cursor:
        cursor.arraysize = fetch_rows
        cursor.prefetchrows = fetch_rows
        cursor.outputtypehandler = _output_type
        if scn is not None:
            await execute_as_of(cursor, sql, binds, calls)
        else:
            await cursor.execute(sql, binds)
            calls.statements += 1
        while True:
            batch = await cursor.fetchmany(fetch_rows)
            calls.fetches += 1
            if not batch:
                return
            for raw in batch:
                yield _assemble(columns, raw)
            if len(batch) < fetch_rows:
                return


async def lob_chunks(
    lob: oracledb.AsyncLOB, kind: str, chunk_bytes: int, calls: Calls
) -> AsyncIterator[bytes]:
    """Stream a LOB: raw bytes for BLOB, UTF-8 for CLOB (never splitting a character)."""
    size = await lob.size()
    calls.lob_calls += 1
    offset = 1
    # CLOB offsets count UTF-16 code units: at most three UTF-8 bytes per unit.
    step = chunk_bytes if kind == "blob" else max(1024, chunk_bytes // 3)
    while offset <= size:
        amount = min(step, size - offset + 1)
        try:
            data = await lob.read(offset, amount)
        except UnicodeDecodeError:
            # The piece ended between the two halves of a surrogate pair; read one unit less.
            data = await lob.read(offset, amount - 1)
            calls.lob_calls += 1
        calls.lob_calls += 1
        if isinstance(data, str):
            if not data:
                raise ValueError("Large object read returned nothing")
            offset += len(data.encode("utf-16-le")) // 2
            yield data.encode("utf-8")
        else:
            if not data:
                raise ValueError("Large object read returned nothing")
            offset += len(data)
            yield bytes(data)


async def first_rows(conn: Connection, tables: Sequence[str]) -> dict[str, int]:
    """Which tables hold at least one row: one statement for all of them."""
    if not tables:
        return {}
    parts = [
        f"select '{identifier(t)}' t, count(*) n from (select 1 from {identifier(t)} "
        "where rownum<=1)"
        for t in tables
    ]
    found = await rows(conn, " union all ".join(parts))
    return {r["t"]: int(r["n"]) for r in found}


async def count_rows(
    conn: Connection,
    tables: Sequence[str],
    scn: int | None = None,
    *,
    where: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> dict[str, int]:
    """Row counts. ``where`` maps a table name to a fixed predicate and its binds."""
    if not tables:
        return {}
    flashback = " as of scn :scn" if scn is not None else ""
    binds: dict[str, Any] = {}
    parts = []
    for table in tables:
        clause = ""
        if where and table in where:
            text, extra = where[table]
            clause = f" where {text}"
            binds.update(extra)
        parts.append(
            f"select '{identifier(table)}' t, count(*) n "
            f"from {identifier(table)}{flashback}{clause}"
        )
    sql = " union all ".join(parts)
    if scn is not None:
        found = await _rows_as_of(conn, sql, scn, binds)
    else:
        found = await rows(conn, sql, binds or None)
    return {r["t"]: int(r["n"]) for r in found}


def _seed_digest(table: str, row: dict[str, Any]) -> str:
    if table == "OPS_WORKER":
        # These are the transient heartbeat of the already identified migration row.
        row = {k: v for k, v in row.items() if k not in {"seen_at", "worker_id"}}
    encoded = json.dumps(row, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


async def remember_seed(conn: Connection, table: str, key: str, value: str) -> None:
    """Record a row created by initialization, in the transaction that created it."""
    row = await one(
        conn, f"select * from {identifier(table)} where {identifier(key)}=:value", {"value": value}
    )
    if row is None:
        raise ValueError(f"Missing initialization row in {table}")
    await execute(
        conn,
        "insert into archive_seed_rows(table_name,key_column,key_value,digest) "
        "values(:table_name,:key_column,:key_value,:digest)",
        {
            "table_name": table,
            "key_column": key,
            "key_value": value,
            "digest": _seed_digest(table, row),
        },
    )


async def unchanged_seed_counts(conn: Connection, tables: set[str]) -> dict[str, int]:
    """Count recorded initialization rows that still have their original values."""
    if not await has_table(conn, "ARCHIVE_SEED_ROWS"):
        return {}
    seeds = await rows(conn, "select table_name,key_column,key_value,digest from archive_seed_rows")
    result: dict[str, int] = {}
    for seed in seeds:
        table, key = seed["table_name"], seed["key_column"]
        if table not in tables:
            continue
        row = await one(
            conn,
            f"select * from {identifier(table)} where {identifier(key)}=:value",
            {"value": seed["key_value"]},
        )
        if row is not None and _seed_digest(table, row) == seed["digest"]:
            result[table] = result.get(table, 0) + 1
    return result


async def remember_migration_seeds(conn: Connection) -> None:
    """Remember only the known migration defaults in a newly initialized notebook."""
    defaults = (
        (
            "JOPLIN_STATE",
            "SINGLETON",
            "1",
            {
                "enabled": 0,
                "generation": None,
                "last_mtime": 0,
                "last_seq": 0,
                "last_activity": None,
                "user_agent": None,
                "last_scan": None,
                "folder_id": None,
                "derived_folder_id": None,
            },
        ),
        ("LEARN_SCHEDULE_STATE", "ID", "1", {"failures": 0, "paused": 0, "last_error": None}),
        ("OPS_WORKER", "SINGLETON", "1", {"seen_at": None, "worker_id": None}),
        (
            "SCHEDULES",
            "ID",
            "01KAR000000000000000000013",
            {
                "name": "ingest.maintain",
                "kind": "ingest.maintain",
                "spec": {"daily_at": "03:30"},
                "payload": {},
                "enabled": 1,
                "last_run_at": None,
                "last_job_id": None,
            },
        ),
        (
            "SCHEDULES",
            "ID",
            "01KAR000000000000000000047",
            {
                "name": "channel.reconcile",
                "kind": "channel.reconcile",
                "spec": {"interval_seconds": 300},
                "payload": {},
                "enabled": 1,
                "last_run_at": None,
                "last_job_id": None,
            },
        ),
    )
    for table, key, value, expected in defaults:
        row = await one(
            conn,
            f"select * from {identifier(table)} where {identifier(key)}=:value",
            {"value": value},
        )
        if row is not None and all(row.get(k) == v for k, v in expected.items()):
            await remember_seed(conn, table, key, value)


# -- loading ----------------------------------------------------------------------------------

_LITERAL_EMPTY = {"clob": "empty_clob()", "blob": "empty_blob()"}
_INPUT_TYPES: dict[str, Any] = {
    "number": oracledb.DB_TYPE_NUMBER,
    "double": oracledb.DB_TYPE_BINARY_DOUBLE,
    "raw": oracledb.DB_TYPE_RAW,
    "boolean": oracledb.DB_TYPE_BOOLEAN,
    "json": oracledb.DB_TYPE_JSON,
    "vector": oracledb.DB_TYPE_VECTOR,
    "clob": oracledb.DB_TYPE_LONG,
    "blob": oracledb.DB_TYPE_LONG_RAW,
}
_ORDER = {"clob": 2, "blob": 2, "json": 1}
JSON_NULL = object()
EMPTY = object()
STREAM = object()


def _value_sql(kind: str, bind: str) -> str:
    if kind == "date":
        return f"to_date({bind},'{DATE_FORMAT}')"
    if kind in ("timestamp", "timestamp_ltz"):
        return f"to_timestamp({bind},'{TIMESTAMP_FORMAT}')"
    if kind == "timestamp_tz":
        return f"to_timestamp_tz({bind},'{TIMESTAMP_TZ_FORMAT}')"
    return bind


def _bind_size(value: Any) -> int:
    """Conservatively count the complete bind graph, including JSON and vector buffers."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        return size + sum(_bind_size(k) + _bind_size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return size + sum(_bind_size(v) for v in value)
    # str size includes its Unicode storage; array.array size includes its vector buffer.
    return size


class TableLoader:
    """Batched inserts into one table.

    LONG binds (inline CLOB/BLOB) go last as Oracle requires; JSON binds as native JSON.
    Values Oracle cannot bind (an empty LOB, a JSON ``null`` document, a streamed LOB) become
    SQL literals, so rows are grouped by which columns use literals. Streamed LOBs are inserted
    one row at a time, returning locators the caller writes in chunks.
    """

    def __init__(
        self,
        conn: Connection,
        table: str,
        columns: Sequence[tuple[str, str]],
        *,
        batch_rows: int,
        batch_bytes: int,
        calls: Calls,
    ) -> None:
        self.conn = conn
        self.table = identifier(table)
        self.order = sorted(range(len(columns)), key=lambda i: _ORDER.get(columns[i][1], 0))
        self.columns = [(identifier(n), k) for n, k in columns]
        self.batch_rows, self.batch_bytes = batch_rows, batch_bytes
        self.calls = calls
        self.pending: dict[tuple[int, ...], list[list[Any]]] = {}
        self.pending_rows = 0
        self.pending_bytes = 0
        self.rows = 0
        self._sql: dict[tuple[int, ...], tuple[str, list[Any]]] = {}

    def _statement(
        self, literals: tuple[int, ...], returning: Sequence[int] = ()
    ) -> tuple[str, list[Any]]:
        key = literals + (-1,) + tuple(returning)
        if key in self._sql:
            return self._sql[key]
        names, values, types = [], [], []
        position = 0
        for index in self.order:
            name, kind = self.columns[index]
            names.append(name)
            if index in literals:
                values.append("json('null')" if kind == "json" else _LITERAL_EMPTY[kind])
            else:
                position += 1
                values.append(_value_sql(kind, f":{position}"))
                types.append(_INPUT_TYPES.get(kind))
        sql = f"insert into {self.table} ({','.join(names)}) values ({','.join(values)})"
        if returning:
            outs = []
            for _ in returning:
                position += 1
                outs.append(f":{position}")
            sql += (
                f" returning {','.join(self.columns[i][0] for i in returning)}"
                f" into {','.join(outs)}"
            )
        self._sql[key] = (sql, types)
        return sql, types

    def _prepare(self, values: Sequence[Any]) -> tuple[tuple[int, ...], list[Any], int]:
        literals: list[int] = []
        bound: list[Any] = []
        size = 0
        for index in self.order:
            value = values[index]
            if value is EMPTY or value is JSON_NULL or value is STREAM:
                literals.append(index)
                continue
            size += _bind_size(value)
            bound.append(value)
        return tuple(literals), bound, size

    async def add(self, values: Sequence[Any]) -> None:
        literals, bound, size = self._prepare(values)
        self.pending.setdefault(literals, []).append(bound)
        self.pending_rows += 1
        self.pending_bytes += size
        if self.pending_rows >= self.batch_rows or self.pending_bytes >= self.batch_bytes:
            await self.flush()

    async def add_streamed(self, values: Sequence[Any]) -> list[oracledb.AsyncLOB]:
        """Insert one row now and return locators for its ``STREAM`` columns (column order)."""
        await self.flush(commit=False)
        literals, bound, _ = self._prepare(values)
        streamed = [i for i in range(len(values)) if values[i] is STREAM]
        sql, types = self._statement(literals, streamed)
        with self.conn.cursor() as cursor:
            outs = [
                cursor.var(
                    oracledb.DB_TYPE_CLOB if self.columns[i][1] == "clob" else oracledb.DB_TYPE_BLOB
                )
                for i in streamed
            ]
            cursor.setinputsizes(*types, *([None] * len(outs)))
            await cursor.execute(sql, [*bound, *outs])
        self.calls.statements += 1
        self.rows += 1
        return [out.getvalue()[0] for out in outs]

    async def write_lob(
        self, lob: oracledb.AsyncLOB, kind: str, chunks: Any, beat: Any = None
    ) -> int:
        """Write chunks (an iterator of bytes) into a locator; returns bytes written."""
        offset = 1
        written = 0
        decoder = codecs.getincrementaldecoder("utf-8")() if kind == "clob" else None
        for chunk in chunks:
            if not chunk:
                continue
            data: str | bytes = decoder.decode(chunk) if decoder else chunk
            if not data:
                continue
            await lob.write(data, offset)
            self.calls.lob_calls += 1
            written += len(chunk)
            offset += len(data.encode("utf-16-le")) // 2 if isinstance(data, str) else len(data)
            if beat is not None:
                await beat()
        if decoder is not None:
            decoder.decode(b"", final=True)
        return written

    async def flush(self, *, commit: bool = True) -> None:
        for literals, batch in self.pending.items():
            sql, types = self._statement(literals)
            with self.conn.cursor() as cursor:
                cursor.setinputsizes(*types)
                await cursor.executemany(sql, batch)
            self.calls.statements += 1
            self.rows += len(batch)
        had = bool(self.pending)
        self.pending.clear()
        self.pending_rows = self.pending_bytes = 0
        if commit and (had or self.conn.transaction_in_progress):
            await self.conn.commit()
            self.calls.commits += 1


# -- restore control --------------------------------------------------------------------------


async def restore_mark(conn: Connection) -> dict[str, Any] | None:
    try:
        return await one(
            conn,
            f"""select restore_id,state,phase,actor,archive,target,progress,error,
            started_at,updated_at,
            round((cast(sys_extract_utc(systimestamp) as date)
              - cast(sys_extract_utc(updated_at) as date))*86400) age_seconds
            from {MARK_TABLE}""",
        )
    except oracledb.Error as exc:
        if error_code(exc) == 942:
            return None
        raise


async def set_mark(
    conn: Connection,
    *,
    restore_id: str,
    state: str,
    phase: str,
    actor: str,
    archive: dict[str, Any],
    target: dict[str, Any],
    running_seconds: float = 60.0,
) -> bool:
    from glm.store import archive_fence

    await archive_fence.close(conn)
    try:
        matched = await execute(
            conn,
            f"""merge into {MARK_TABLE} m using (select 1 s from dual) x on (m.singleton=x.s)
            when matched then update set restore_id=:id,state=:state,phase=:phase,actor=:actor,
              archive=:archive,target=:target,progress=json('{{}}'),error=null,
              started_at=systimestamp,updated_at=systimestamp
              where m.state not in ('restoring','migrating')
                 or (cast(sys_extract_utc(systimestamp) as date)
                     - cast(sys_extract_utc(m.updated_at) as date))*86400 >= :running_seconds
            when not matched then insert (singleton,restore_id,state,phase,actor,archive,target)
              values (1,:id,:state,:phase,:actor,:archive,:target)""",
            {
                "id": restore_id,
                "state": state,
                "phase": phase,
                "actor": actor,
                "archive": archive,
                "target": target,
                "running_seconds": float(running_seconds),
            },
        )
    except oracledb.Error as exc:
        if error_code(exc) == 1:
            await conn.rollback()
            return False
        raise
    if matched == 0:
        await conn.rollback()
        return False
    try:
        await execute(
            conn,
            """update schema_migrations set checksum=:c
            where version=(select max(version) from schema_migrations)""",
            {"c": SENTINEL},
        )
    except oracledb.Error as exc:
        if error_code(exc) != 942:
            raise
    await conn.commit()
    return True


async def update_mark(
    conn: Connection,
    *,
    restore_id: str | None = None,
    state: str | None = None,
    phase: str | None = None,
    progress: dict[str, Any] | None = None,
    target: dict[str, Any] | None = None,
    error: str | None = None,
) -> int:
    assignments = ["updated_at=systimestamp"]
    binds: dict[str, Any] = {}
    if state is not None:
        assignments.append("state=:state")
        binds["state"] = state
    if phase is not None:
        assignments.append("phase=:phase")
        binds["phase"] = phase
    if progress is not None:
        assignments.append("progress=:progress")
        binds["progress"] = progress
    if target is not None:
        assignments.append("target=:target")
        binds["target"] = target
    if error is not None:
        assignments.append("error=:error")
        binds["error"] = error
    where = ""
    if restore_id is not None:
        where = " where restore_id=:restore_id"
        binds["restore_id"] = restore_id
    return await execute(conn, f"update {MARK_TABLE} set {','.join(assignments)}{where}", binds)


async def clear_mark(
    conn: Connection, *, restore_id: str | None = None, completed: bool = False
) -> int:
    from glm.store import archive_fence

    if restore_id is not None:
        deleted = await execute(
            conn, f"delete from {MARK_TABLE} where restore_id=:id", {"id": restore_id}
        )
    else:
        deleted = await execute(conn, f"delete from {MARK_TABLE}")
    if deleted:
        await archive_fence.reopen(conn, restore_id=restore_id if completed else None)
    return deleted


async def schema_objects(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select object_name,object_type from user_objects
        where object_type in ('TABLE','VIEW','SEQUENCE','SYNONYM','PROCEDURE','FUNCTION',
          'PACKAGE','TYPE','MATERIALIZED VIEW')
        and object_name not like 'BIN$%'
        and (object_type<>'TABLE' or object_name in (select table_name from user_tables
          where secondary='N' and nested='NO' and (iot_type is null or iot_type='IOT')))
        and object_name not in (:keep, 'ARCHIVE_FENCE')""",
        {"keep": MARK_TABLE},
    )


async def drop_schema(conn: Connection, calls: Calls, beat: Any = None) -> int:
    """Drop every schema object except the restore mark and mining models.

    The text-index preference lives in Oracle Text's dictionary and the embedding model is a
    mining model; both survive, as ``glm db init`` prepared them.
    """
    await execute(conn, "alter session set ddl_lock_timeout=60")
    dropped = 0
    try:
        order = ["MATERIALIZED VIEW", "VIEW", "TABLE", "SYNONYM", "SEQUENCE", "PROCEDURE",
                 "FUNCTION", "PACKAGE", "TYPE"]  # fmt: skip
        found = await schema_objects(conn)
        calls.statements += 2
        for kind in order:
            for item in found:
                if item["object_type"] != kind:
                    continue
                name = item["object_name"]
                if not _plain_identifier(name):
                    continue
                statement = {
                    "TABLE": f"drop table {name} cascade constraints purge",
                    "TYPE": f"drop type {name} force",
                }.get(kind, f"drop {kind.lower()} {name}")
                try:
                    await execute(conn, statement)
                    dropped += 1
                except oracledb.Error as exc:
                    # Already gone with its parent (e.g. an index-organized secondary object).
                    if error_code(exc) not in (942, 4043, 2289, 1434, 12003):
                        raise
                calls.statements += 1
                if beat is not None:
                    await beat()
    finally:
        try:
            await execute(conn, "alter session set ddl_lock_timeout=0")
            calls.statements += 1
        except Exception:
            pass
    return dropped


async def journal_set_checksum(conn: Connection, version: int, checksum: str) -> None:
    await execute(
        conn,
        "update schema_migrations set checksum=:c where version=:v",
        {"c": checksum, "v": version},
    )


async def create_vector_table(conn: Connection, table: str, dims: int) -> None:
    """The DDL of ``glm.store.vectors.create_set``, for restoring an embedding set's table."""
    if not 1 <= dims <= 65535:
        raise ValueError("dims must be between 1 and 65535")
    await execute(
        conn,
        f"""create table {identifier(table)} (chunk_id varchar2(26) primary key
        references chunks(id) on delete cascade,
        embedding vector({int(dims)}, float32) not null)""",
    )


async def set_triggers(conn: Connection, tables: Sequence[str], enabled: bool) -> int:
    action = "enable" if enabled else "disable"
    found = await rows(
        conn,
        """select distinct table_name from user_triggers where base_object_type='TABLE'
        and table_name in (select value from json_table(:t,'$[*]' columns(value varchar2(128)
        path '$')))""",
        {"t": json.dumps(list(tables))},
    )
    for row in found:
        await execute(conn, f"alter table {identifier(row['table_name'])} {action} all triggers")
    return len(found) + 1


async def set_constraint(conn: Connection, table: str, constraint: str, enabled: bool) -> None:
    action = "enable validate" if enabled else "disable"
    await execute(
        conn, f"alter table {identifier(table)} {action} constraint {identifier(constraint)}"
    )


async def identity_always(conn: Connection, table: str, column: str, *, restore: bool) -> None:
    name, col = identifier(table), identifier(column)
    if restore:
        await execute(
            conn,
            f"alter table {name} modify ({col} generated always as identity "
            "(start with limit value))",
        )
    else:
        await execute(conn, f"alter table {name} modify ({col} generated by default as identity)")


async def identity_resync(conn: Connection, table: str, column: str) -> None:
    await execute(
        conn,
        f"alter table {identifier(table)} modify ({identifier(column)} generated by default "
        "as identity (start with limit value))",
    )


async def clear_columns(conn: Connection, targets: Sequence[tuple[str, str]]) -> int:
    """Set nullable 'moment' columns (leases, lock owners) to NULL after a restore."""
    count = 0
    for table, column in targets:
        name, col = identifier(table), identifier(column)
        count += await execute(conn, f"update {name} set {col}=null where {col} is not null")
    return count


async def nullable_job_fk_columns(conn: Connection) -> list[tuple[str, str]]:
    """Single-column nullable foreign keys that name a row of ``jobs``.

    A column that does not allow null is omitted: it cannot be cleared. The
    caller reports that column instead of writing null into it.
    """
    found = await rows(
        conn,
        """select cc.table_name,cc.column_name
        from user_constraints c
        join user_constraints p
          on p.constraint_name=c.r_constraint_name and p.owner=c.r_owner
        join user_cons_columns cc on cc.constraint_name=c.constraint_name
        join user_tab_columns col
          on col.table_name=cc.table_name and col.column_name=cc.column_name
        where c.constraint_type='R' and p.table_name='JOBS'
          and p.constraint_type in ('P','U') and col.nullable='Y'
          and not exists (
            select 1 from user_cons_columns more
            where more.constraint_name=c.constraint_name and more.position>1)
        order by cc.table_name,cc.column_name""",
    )
    return [(row["table_name"], row["column_name"]) for row in found]


async def channel_job_ids(conn: Connection, scn: int) -> set[str]:
    """Ids of ``channel.*`` jobs as of ``scn``: the jobs a credential-free export leaves out."""
    found = await _rows_as_of(
        conn,
        "select id from jobs as of scn :scn where instr(kind,:channel_prefix)=1",
        scn,
        CHANNEL_JOB_BINDS,
    )
    return {str(row["id"]) for row in found}


async def delete_channel_jobs(conn: Connection) -> int:
    """Drop channel jobs whose rows a credential-free restore does not keep.

    Nullable foreign keys that name those jobs are cleared first, in this same
    transaction, so a row that stays does not name a job that is deleted.
    """
    for table, column in await nullable_job_fk_columns(conn):
        name, col = identifier(table), identifier(column)
        await execute(
            conn,
            f"""update {name} set {col}=null
            where {col} in (select id from jobs where instr(kind,:channel_prefix)=1)""",
            {"channel_prefix": CHANNEL_JOB_PREFIX},
        )
    return await execute(
        conn,
        "delete from jobs where instr(kind,:channel_prefix)=1",
        {"channel_prefix": CHANNEL_JOB_PREFIX},
    )


async def supersede_reembed_jobs(conn: Connection) -> int:
    """Retire archived rebuilds while preserving their history and the destination model."""
    return await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null,last_error=:reason
        where kind='notebook.reembed' and state in ('queued','running')""",
        {"reason": "Superseded by the destination embedding rebuild after archive restore"},
    )


async def requeue_running_jobs(conn: Connection, note: str) -> int:
    """Jobs that were running at the snapshot are queued again without consuming an attempt."""
    return await execute(
        conn,
        """update jobs set state='queued',locked_by=null,lease_until=null,
        attempts=greatest(attempts-1,0),started_at=null,run_after=systimestamp,
        progress=json('{}'),last_error=:note where state='running'""",
        {"note": note},
    )


async def interrupt_streaming_messages(conn: Connection) -> int:
    """Answers that were being written at the snapshot are restored as failed (interrupted)."""
    count = 0
    if await has_table(conn, "MESSAGES"):
        count += await execute(conn, "update messages set status='failed' where status='streaming'")
    if await has_table(conn, "RESEARCH_MESSAGES"):
        from glm.store import research

        count += await research.recover(conn, restored=True)
    return count


SAMPLE_CHARS = 1000
TEXT_SYNC_TIMEOUT_MS = 30_000
_NON_WORD_EDGE_RE = re.compile(r"^\W+|\W+$")
_ASCII_WORD_RE = re.compile(r"^[A-Za-z]{4,30}$")
_HAN_PAIR_RE = re.compile(r"[\u3400-\u9fff\U00020000-\U0002ffff]{2}")
# Oracle Text CTXSYS.DEFAULT_STOPLIST (BASIC_STOPLIST) English stopwords.
_STOPWORDS = frozenset({
    "a", "all", "almost", "also", "although", "an", "and", "any", "are", "as", "at",
    "be", "because", "been", "both", "but", "by", "can", "could", "d", "did", "do",
    "does", "either", "for", "from", "had", "has", "have", "having", "he", "her",
    "here", "hers", "him", "his", "how", "however", "i", "if", "in", "into", "is",
    "it", "its", "just", "ll", "me", "might", "mr", "mrs", "ms", "my", "no", "non",
    "nor", "not", "of", "on", "one", "only", "onto", "or", "our", "ours", "s",
    "shall", "she", "should", "since", "so", "some", "still", "such", "t", "than",
    "that", "the", "their", "them", "then", "there", "therefore", "these", "they",
    "this", "those", "though", "through", "thus", "to", "too", "until", "ve", "very",
    "was", "we", "were", "what", "when", "where", "whether", "which", "while",
    "whilst", "who", "whose", "why", "will", "with", "would", "yet", "you", "your",
    "yours",
})  # fmt: skip


async def _find_sample_term(
    conn: Connection, searchable: Sequence[tuple[str, str]]
) -> tuple[str | None, list[dict[str, str]]]:
    tried: list[dict[str, str]] = []
    for sample_id, term in searchable:
        tried.append({"id": sample_id, "term": term})
        hit = await one(
            conn,
            "select count(*) n from chunks where id=:id and contains(text_content,:q)>0",
            {"id": sample_id, "q": "{" + term + "}"},
        )
        if hit and hit["n"]:
            return term, tried
    return None, tried


async def _sync_text_index(conn: Connection) -> str | None:
    prev_timeout = getattr(conn, "call_timeout", 0)
    try:
        try:
            conn.call_timeout = (
                min(prev_timeout, TEXT_SYNC_TIMEOUT_MS) if prev_timeout else TEXT_SYNC_TIMEOUT_MS
            )
        except Exception:
            pass
        await execute(conn, "begin ctx_ddl.sync_index('CHUNKS_TEXT_IDX', maxtime => 1); end;")
        return None
    except Exception as exc:
        return (str(exc).strip().splitlines() or [type(exc).__name__])[0]
    finally:
        try:
            conn.call_timeout = prev_timeout
        except Exception:
            pass


async def _text_index_counts(conn: Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, view, col in (
        ("text_pending", "ctx_user_pending", "pnd_index_name"),
        ("text_errors", "ctx_user_index_errors", "err_index_name"),
    ):
        try:
            row = await one(
                conn,
                f"select count(*) n from {view} where {col}='CHUNKS_TEXT_IDX'",
            )
            if row is not None and row.get("n") is not None:
                out[key] = int(row["n"])
        except Exception:
            pass
    return out


def search_failure_detail(search: dict[str, Any]) -> str:
    parts: list[str] = []
    tried = search.get("text_tried") or []
    if tried:
        formatted = ", ".join(f"{item['id']} ({item['term']!r})" for item in tried)
        parts.append(f"tried {formatted}")
    idx_info: list[str] = []
    if "text_pending" in search:
        idx_info.append(f"pending={search['text_pending']}")
    if "text_errors" in search:
        idx_info.append(f"errors={search['text_errors']}")
    if "text_sync_error" in search:
        idx_info.append(f"sync_error={search['text_sync_error']}")
    if idx_info:
        parts.append(f"CHUNKS_TEXT_IDX {', '.join(idx_info)}")
    return "; ".join(parts)


async def search_checks(conn: Connection, vector_table: str | None) -> dict[str, Any]:
    """After loading: a keyword search and a nearest-neighbour search each find a known passage."""
    if conn.transaction_in_progress:
        await conn.commit()
    result: dict[str, Any] = {}
    samples = await rows(
        conn,
        f"""select id,dbms_lob.getlength(text_content) len,
        dbms_lob.substr(text_content,{SAMPLE_CHARS},1) text from chunks
        where dbms_lob.getlength(text_content)>=4 order by id fetch first 3 rows only""",
    )
    if not samples:
        return {"text_index": "no passages", "vector_index": "no passages"}
    searchable = [
        (s["id"], term)
        for s in samples
        for term in _search_terms(s["text"] or "", int(s["len"] or 0) > SAMPLE_CHARS)
    ]
    if not searchable:
        result["text_tried"] = []
        result["text_index"] = "no searchable word in the sample passage"
    else:
        matched, tried = await _find_sample_term(conn, searchable)
        if matched is None:
            sync_error = await _sync_text_index(conn)
            if sync_error is not None:
                result["text_sync_error"] = sync_error
            matched, tried = await _find_sample_term(conn, searchable)
        result["text_tried"] = tried
        if matched is not None:
            result["text_index"] = True
            result["text_term"] = matched
        else:
            result["text_index"] = False
            result["text_term"] = searchable[0][1]
            result.update(await _text_index_counts(conn))
            result["detail"] = search_failure_detail(result)
    if vector_table:
        table = identifier(vector_table)
        probe = await one(
            conn, f"select chunk_id from {table} order by chunk_id fetch first 1 rows only"
        )
        if probe is None:
            result["vector_index"] = "no vectors"
        else:
            nearest = await rows(
                conn,
                f"""select chunk_id from {table} order by vector_distance(embedding,
                (select embedding from {table} where chunk_id=:id),COSINE),chunk_id
                fetch first 5 rows only""",
                {"id": probe["chunk_id"]},
            )
            result["vector_index"] = probe["chunk_id"] in {r["chunk_id"] for r in nearest}
    if conn.transaction_in_progress:
        await conn.commit()
    return result


def _search_terms(text: str, cut: bool = False) -> list[str]:
    pieces = text.split()
    if cut and pieces:
        pieces = pieces[:-1]
    seen: set[str] = set()
    words: list[str] = []
    for piece in pieces:
        cleaned = _NON_WORD_EDGE_RE.sub("", piece)
        if _ASCII_WORD_RE.fullmatch(cleaned):
            word = cleaned.lower()
            if word not in _STOPWORDS and word not in seen:
                seen.add(word)
                words.append(word)
    words.sort(key=len, reverse=True)
    terms = words[:3]
    if len(terms) < 3:
        han = _HAN_PAIR_RE.search(text)
        if han:
            terms.append(han.group(0))
    return terms


async def _retained_tablespace_bytes(conn: Connection) -> int:
    """Bytes in the default tablespace that ``drop_schema`` does not free.

    A dropped table frees its own segments and those of its indexes and LOBs. It also
    frees secondary tables of its domain indexes (``user_secondary_objects``) and
    auxiliary tables of its vector indexes (the same classification export uses), each
    with their indexes, LOBs, and partitions. Follow storage owned by a dropped
    parent too. The restore mark, the fence, and mining-model tables stay.
    """
    row = await one(
        conn,
        f"""with dropped as (
            select t.table_name from user_tables t
            where t.secondary='N' and t.nested='NO'
              and (t.iot_type is null or t.iot_type='IOT')
              and t.table_name not in (:keep, 'ARCHIVE_FENCE')
              and t.table_name not like 'BIN$%'
              and regexp_like(t.table_name, '^[A-Za-z][A-Za-z0-9_]{{0,127}}$')
        ), roots as (
            select table_name from dropped
            union
            select s.secondary_object_name
            from user_secondary_objects s
            join user_indexes i on i.index_name=s.index_name
            where i.table_name in (select table_name from dropped)
            union
            select v.table_name from ({_VECTOR_AUX_SQL}) v
            where v.base_table in (select table_name from dropped)
        ), storage_children as (
            select table_name, iot_name parent_name from user_tables
            where iot_type in ('IOT_OVERFLOW','IOT_MAPPING')
            union all
            select table_name, parent_table_name from user_nested_tables
        ), gone as (
            select table_name from roots
            union
            select table_name from storage_children
            start with parent_name in (select table_name from roots)
            connect by nocycle prior table_name=parent_name
        ), freed as (
            select table_name segment_name from gone
            union
            select i.index_name from user_indexes i
            where i.table_name in (select table_name from gone)
            union
            select l.segment_name from user_lobs l
            where l.table_name in (select table_name from gone)
            union
            select l.index_name from user_lobs l
            where l.index_name is not null
              and l.table_name in (select table_name from gone)
            union
            select p.partition_name from user_tab_partitions p
            where p.table_name in (select table_name from gone)
            union
            select p.subpartition_name from user_tab_subpartitions p
            where p.table_name in (select table_name from gone)
            union
            select p.partition_name from user_ind_partitions p
            where p.index_name in (
                select i.index_name from user_indexes i
                where i.table_name in (select table_name from gone))
            union
            select p.subpartition_name from user_ind_subpartitions p
            where p.index_name in (
                select i.index_name from user_indexes i
                where i.table_name in (select table_name from gone))
            union
            select p.lob_partition_name from user_lob_partitions p
            where p.table_name in (select table_name from gone)
            union
            select p.lob_indpart_name from user_lob_partitions p
            where p.lob_indpart_name is not null
              and p.table_name in (select table_name from gone)
            union
            select p.lob_subpartition_name from user_lob_subpartitions p
            where p.table_name in (select table_name from gone)
            union
            select p.lob_indsubpart_name from user_lob_subpartitions p
            where p.lob_indsubpart_name is not null
              and p.table_name in (select table_name from gone)
        )
        select nvl(sum(s.bytes),0) b from user_segments s
        where s.tablespace_name=(select default_tablespace from user_users)
          and not exists (
            select 1 from freed f where f.segment_name=s.segment_name
          )""",
        {"keep": MARK_TABLE},
    )
    return int((row or {}).get("b") or 0)


async def target_available_bytes(conn: Connection, quota_gb: float) -> int:
    """Bytes a restore may still allocate in the default tablespace.

    The cap is ``ops.tablespace_quota`` (None is unlimited, bounded here by ``quota_gb``).
    Segments ``drop_schema`` keeps, including ``ARCHIVE_RESTORE``, are subtracted.
    A failure to read the quota propagates; it is not treated as the configured size.
    """
    from glm.store import ops

    cap = await ops.tablespace_quota(conn)
    retained = await _retained_tablespace_bytes(conn)
    configured = int(quota_gb * 1024**3)
    bound = configured if cap is None else min(configured, cap)
    return max(0, bound - retained)
