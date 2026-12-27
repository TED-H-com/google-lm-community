"""DDL acquisition regressions for portable exports."""

from pathlib import Path

import oracledb
import pytest
from archive_support import FAST
from conftest import Sandbox

from glm.archive.export import export_file
from glm.db.sql import execute
from glm.store import archive as store


async def test_export_retries_ddl_before_header(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = store.journal
    changed = False
    refused = False

    async def journal(conn, scn=None):
        nonlocal changed, refused
        if scn is not None and not changed:
            changed = True
            async with db.connection() as ddl:
                await execute(ddl, "alter table schema_migrations move")
        try:
            return await original(conn, scn)
        except oracledb.Error as exc:
            from glm.db.sql import error_code

            refused = error_code(exc) == 1466
            raise

    monkeypatch.setattr(store, "journal", journal)
    result = await export_file(db.registry, db.slug, tmp_path / "ddl.glma", settings=FAST)
    assert changed and refused, "test must observe a real ORA-01466 before the successful retry"
    assert result["verified"]
