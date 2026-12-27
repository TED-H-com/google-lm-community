"""Advance only the live browser harness's owned source/schedule clocks; never run jobs here."""

import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import execute, transaction
from glm.dto import SourcePatch, now
from glm.store import sources


async def main(settings: Settings, slug: str, source_id: str, phase: str) -> None:
    assert slug == os.environ["GLM_E2E_NOTEBOOK"]
    registry = DatabaseRegistry(settings)
    try:
        async with registry.connection(slug) as conn, transaction(conn):
            source = await sources.get(conn, source_id)
            assert source and source.kind == "url"
            if phase == "refresh":
                metadata = {
                    **source.metadata,
                    "learn": {
                        **source.metadata.get("learn", {}),
                        "next_check_at": (now() - timedelta(days=2)).isoformat(),
                    },
                }
                await sources.update(conn, source_id, SourcePatch(metadata=metadata))
                schedule = "learn.daily"
            elif phase == "retention":
                assert source.current_version == 2
                await execute(
                    conn,
                    "update source_versions set created_at=systimestamp-interval '31' day "
                    "where source_id=:source and version=2",
                    {"source": source_id},
                )
                schedule = "ingest.maintain"
            else:
                raise ValueError(phase)
            assert (
                await execute(
                    conn,
                    "update schedules set next_run_at=systimestamp-interval '1' second "
                    "where name=:name and enabled=1",
                    {"name": schedule},
                )
                == 1
            )
    finally:
        await registry.close()


if __name__ == "__main__":
    fixture_settings = Settings()
    assert (
        fixture_settings.databases_file.parent.resolve()
        == Path(os.environ["GLM_LIVE_FIXTURES"]).resolve()
    )
    asyncio.run(main(fixture_settings, *sys.argv[1:]))
