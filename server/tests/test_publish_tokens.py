"""Publisher schema, exclusive credentials and rotation against real Oracle."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from conftest import Sandbox
from test_api_exposure import OWNER, client_for

from glm.db import migrations
from glm.db.sql import execute, one, transaction
from glm.dto import TokenCreate
from glm.store import tokens

SERVER = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "values",
    [
        {"scopes": ["ingest"]},
        {"scopes": ["ingest", "read"], "producer": "curator"},
        {"scopes": ["ingest", "ingest"], "producer": "curator"},
        {"scopes": ["write"], "producer": "curator"},
        {"scopes": ["ingest"], "producer": "Curator"},
        {"scopes": ["ingest"], "producer": "../curator"},
    ],
)
def test_exclusive_token_dto(values):
    with pytest.raises(ValueError):
        TokenCreate(name="publisher", **values)


async def test_schema_upgrade_and_repeat(raw_db: Sandbox):
    async with raw_db.connection() as conn:
        versions = {m.version for m in migrations.discover()} - {15}
        await migrations.migrate(conn, versions=versions)
        assert await migrations.migrate(conn) == [15]
        assert await migrations.migrate(conn) == []
        assert (await one(conn, "select count(*) n from publish_producers")) == {"n": 0}


async def test_tokens_rotation_and_database_constraint(db: Sandbox):
    async with db.connection() as conn, transaction(conn):
        first = await tokens.create(
            conn, TokenCreate(name="first", scopes=["ingest"], producer="curator")
        )
        second = await tokens.create(
            conn, TokenCreate(name="second", scopes=["ingest"], producer="curator")
        )
        assert first.token.startswith("glmi_") and len(first.token) == 69
        assert first.record.producer == "curator"
        assert first.record.producer_id == second.record.producer_id
        assert (await tokens.verify(conn, first.token, record_use=False)) == first.record
        assert await tokens.verify(conn, first.token[5:], record_use=False) is None
        with pytest.raises(Exception, match="ORA-20015"):
            await execute(
                conn,
                "update access_tokens set scopes=:s where id=:id",
                {"s": ["ingest", "read"], "id": first.record.id},
            )
        assert (await tokens.list_tokens(conn)).items[0].producer == "curator"
        await tokens.revoke(conn, first.record.id)
        assert await tokens.verify(conn, first.token, record_use=False) is None
        assert await tokens.verify(conn, second.token, record_use=False)


async def test_token_api_and_cli(db: Sandbox):
    async with client_for(db) as client:
        created = await client.post(
            "/api/v1/notebooks/test/tokens",
            headers=OWNER,
            json={"name": "publisher", "scopes": ["ingest"], "producer": "curator"},
        )
        assert created.status_code == 201, created.text
        assert created.json()["record"]["producer"] == "curator"
        invalid = await client.post(
            "/api/v1/notebooks/test/tokens",
            headers=OWNER,
            json={"name": "publisher", "scopes": ["ingest", "tokens"], "producer": "curator"},
        )
        assert invalid.status_code == 422
    process = await asyncio.create_subprocess_exec(
        "uv",
        "--directory",
        str(SERVER),
        "run",
        "glm",
        "token",
        "create",
        "test",
        "--name",
        "rotated",
        "--scope",
        "ingest",
        "--producer",
        "curator",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0, stderr.decode()
    assert json.loads(stdout)["record"]["producer"] == "curator"


@pytest.mark.parametrize(
    "step", range(len(next(m for m in migrations.discover() if m.version == 15).statements))
)
async def test_publish_migration_resumes_after_interruption(
    raw_db: Sandbox, monkeypatch, step: int
):
    async with raw_db.connection() as conn:
        await migrations.migrate(conn, versions={m.version for m in migrations.discover()} - {15})
        original = migrations.execute
        target = next(m for m in migrations.discover() if m.version == 15).statements[step]

        async def interrupted(connection, sql, *args, **kwargs):
            result = await original(connection, sql, *args, **kwargs)
            if sql == target:
                raise RuntimeError("simulated interruption after committed publisher DDL")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(migrations, "execute", interrupted)
            with pytest.raises(RuntimeError, match="simulated interruption"):
                await migrations.migrate(conn)
        assert await migrations.migrate(conn) == [15]
        assert await migrations.migrate(conn) == []
