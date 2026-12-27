"""Operator lifecycle operations; DDL must run on a dedicated acquired connection."""

from collections.abc import Collection
from typing import cast

import oracledb

from glm.config import Settings
from glm.db import migrations, models
from glm.db.budget import budget
from glm.db.pool import SessionPool
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.session import SafeConnection
from glm.db.sql import Connection, execute, identifier, one, rows
from glm.dto import Diagnosis, Notebook, ScheduleSpec
from glm.embed.fake import FakeEmbedder
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings
from glm.store import archive, jobs, notebook, schedules, vectors


async def bootstrap(config: DatabaseConfig, admin_user: str, admin_password: str) -> None:
    """Create a schema once, grant developer/text roles and quota in its default tablespace."""
    args = config.connect_args()
    args.update(user=admin_user, password=admin_password)

    async def connect() -> SafeConnection:
        # An administrator cannot read the target schema's notebook identity yet.
        lease = await budget.acquire(("bootstrap", config.dsn, admin_user.upper()), 1)
        try:
            conn = cast(
                SafeConnection,
                await oracledb.connect_async(conn_class=SafeConnection, **cast(dict, args)),
            )
        except BaseException:
            lease.release()
            raise
        conn.budget_release = lease.release
        lease.ready()
        return conn

    pool = SessionPool(connect, max=1)
    budget.register(pool)
    try:
        conn = await pool.acquire()
        user = identifier(config.user)
        found = await one(conn, "select username from all_users where username=:u", {"u": user})
        row = await one(
            conn,
            """select property_value from database_properties
            where property_name='DEFAULT_PERMANENT_TABLESPACE'""",
        )
        if not row:
            raise RuntimeError("Cannot discover the database default permanent tablespace")
        tablespace = identifier(row["property_value"])
        if not found:
            password = config.secret()
            if any(c in password for c in ('"', "\x00", "\n", "\r")):
                raise ValueError("Oracle schema passwords cannot contain quotes or line breaks")
            await execute(
                conn,
                f'create user {user} identified by "{password}" default tablespace {tablespace}',
            )
        await execute(conn, f"grant DB_DEVELOPER_ROLE, CTXAPP to {user}")
        await execute(conn, f"alter user {user} quota unlimited on {tablespace}")
    finally:
        await pool.close()


async def initialize(
    registry: DatabaseRegistry, slug: str, title: str, embedding: str = "oracle_onnx"
) -> Notebook:
    if embedding not in {"oracle_onnx", "fake"}:
        raise ValueError("embedding must be oracle_onnx or fake")
    if not title or len(title) > 400:
        raise ValueError("title must contain 1..400 characters")
    registry.invalidate(slug)
    async with registry.connection(slug) as conn:
        # Creating the vector table and publishing initial rows are still schema setup.
        with call_limit(conn, OpsSettings().migration_call_seconds):
            fresh_schema = not await archive.has_table(conn, "SCHEMA_MIGRATIONS")
            await migrations.migrate(conn)
            new_notebook = await notebook.get(conn) is None
            if new_notebook and fresh_schema:
                await archive.remember_migration_seeds(conn)
            result = await notebook.create(conn, title)
            if new_notebook:
                await archive.remember_seed(conn, "NOTEBOOK", "ID", result.id)
            await conn.commit()
            sets = await vectors.list_sets(conn)
            if not sets:
                if embedding == "oracle_onnx":
                    path = await models.fetch(registry.settings)
                    await models.load(conn, path)
                    await vectors.create_set(
                        conn,
                        embedding,
                        models.MODEL_NAME,
                        384,
                        {"document_prefix": "passage: ", "query_prefix": "query: "},
                        initialization_seed=new_notebook,
                    )
                else:
                    await vectors.create_set(
                        conn, "fake", FakeEmbedder.model, 384, initialization_seed=new_notebook
                    )
            if not any(s.name == "keepalive" for s in await schedules.list_schedules(conn)):
                schedule = await schedules.upsert(
                    conn, "keepalive", "keepalive", ScheduleSpec(daily_at="03:00")
                )
                if new_notebook:
                    await archive.remember_seed(conn, "SCHEDULES", "ID", schedule.id)
            await conn.commit()
            registry.invalidate(slug)
            return result


async def keepalive(conn: Connection) -> None:
    await one(conn, "select 1 from dual")


async def check(
    conn: Connection,
    settings: Settings | None = None,
    *,
    handler_kinds: Collection[str] | None = None,
) -> Diagnosis:
    checks: dict[str, bool] = {"connectivity": True}
    details: dict[str, str] = {}
    roles = {r["role"] for r in await rows(conn, "select role from session_roles")}
    checks["privileges"] = {"DB_DEVELOPER_ROLE", "CTXAPP"} <= roles
    details["privileges"] = ", ".join(sorted(roles))
    for name, sql in {
        "oracle_text": (
            "select pre_name,pre_object from ctx_user_preferences where pre_name='GLM_LEXER'"
        ),
        "vector_type": "select vector_dimension_count(to_vector('[1,2,3]')) n from dual",
    }.items():
        try:
            row = await one(conn, sql)
            checks[name] = bool(row) and (
                name != "oracle_text" or row["pre_object"] == "WORLD_LEXER"
            )
            details[name] = str(row)
        except Exception as exc:
            checks[name], details[name] = False, str(exc)
    checks["model_present"] = await models.present(conn)
    details["model_present"] = models.MODEL_NAME + (
        " present" if checks["model_present"] else " absent (optional for fake)"
    )
    if handler_kinds is not None:
        waiting = await jobs.waiting_kinds(conn, handler_kinds)
        checks["job_handlers"] = not waiting
        details["job_handlers"] = (
            "Waiting for a capable worker (unsupported in this process): " + str(waiting)
            if waiting
            else "All queued job kinds have a handler in this process"
        )
    return Diagnosis(checks=checks, details=details)
