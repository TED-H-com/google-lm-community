"""Real idle pools and unreachable local endpoints, with statement counting."""

import asyncio
import os
import secrets
import time

import oracledb
import pytest
from learn_support import Sandbox

from glm.db.lifecycle import bootstrap, initialize
from glm.db.sql import execute, identifier
from glm.jobs.worker import Worker


def admin_args() -> dict[str, str]:
    return {k: os.environ["GLM_TEST_ADMIN_" + k.upper()] for k in ("dsn", "user", "password")}


@pytest.mark.measure
async def test_ten_notebook_idle_tick(db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    registry = db.registry
    owned = []
    registry.settings.pool_max = 2
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    dead_port = server.sockets[0].getsockname()[1]
    worker = Worker(registry)
    try:
        for index in range(6):
            name = "GLMT_" + secrets.token_hex(12).upper()
            cfg = db.config.model_copy(update={"user": name})
            await bootstrap(cfg, admin_args()["user"], admin_args()["password"])
            owned.append(name)
            with db.path.open("a") as file:
                file.write(
                    f'\n[databases.ready{index}]\ndsn="{cfg.dsn}"\nuser="{name}"\n'
                    f'password_env="{cfg.password_env}"\n'
                )
            await initialize(registry, f"ready{index}", f"Ready {index}", "fake")
        for index in range(3):
            with db.path.open("a") as file:
                file.write(
                    f'\n[databases.stopped{index}]\ndsn="127.0.0.1:{dead_port}/absent"\n'
                    'user="X"\npassword="unused"\n'
                )
        begin = time.perf_counter()
        assert await worker.tick() == 0
        cold = time.perf_counter() - begin
        statements = []
        original = oracledb.AsyncCursor.execute

        async def counted(self, statement, *args, **kwargs):
            statements.append(statement)
            return await original(self, statement, *args, **kwargs)

        monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
        begin = time.perf_counter()
        assert await worker.tick() == 0
        warm = time.perf_counter() - begin
        assert len(statements) == 7, statements
        statements.clear()
        assert await worker.tick(respect_backoff=True) == 0
        assert not statements
        for slug in ["test"] + [f"ready{i}" for i in range(6)]:
            pool = await registry.pool(slug)
            assert pool.busy == 0 and pool.opened <= 2
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        assert cold < 15 and warm < 5
        print(
            f"TEN_NOTEBOOK_TICK cold={cold:.3f}s warm={warm:.3f}s "
            "warm_statements=7 backoff_statements=0 unreachable=3 max_pool=2; "
            "13ms/statement target aggregate=91ms"
        )
    finally:
        worker.stop()
        await worker.drain()
        server.close()
        await server.wait_closed()
        await registry.close()
        async with oracledb.connect_async(**admin_args()) as admin:
            for name in owned:
                await execute(admin, f"drop user {identifier(name)} cascade")


async def test_idle_tick_releases_sessions(db: Sandbox) -> None:
    worker = Worker(db.registry)
    try:
        assert await worker.tick() == 0
        assert await worker.tick(respect_backoff=True) == 0
        assert (await db.registry.pool(db.slug)).busy == 0
    finally:
        worker.stop()
        await worker.drain()
