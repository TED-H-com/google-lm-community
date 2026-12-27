"""Clean-up of the extra notebook schemas the MCP tests create themselves."""

import oracledb
from conftest import admin_args

from glm.db.sql import execute, identifier


async def drop_own_schema(username: str) -> None:
    """Drop a schema this test created; its registry must already have been closed.

    ORA-01940 is a lifecycle failure, never a reason to kill sessions or retry.
    """
    assert username.startswith("GLMT_")
    async with oracledb.connect_async(**admin_args()) as conn:
        await execute(conn, f"drop user {identifier(username)} cascade")
