"""Console entry point; command modules export ``app`` and optionally ``name``."""

import asyncio
import logging
import os
import signal
from typing import Annotated

import typer
import uvicorn

from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.discovery import modules
from glm.jobs.worker import HandlerDidNotStop, Worker
from glm.ops.environment import load

app = typer.Typer(no_args_is_help=True, help="google-lm research workspace")


@app.callback()
def _init_environment() -> None:
    load()


@app.command()
def serve(
    host: Annotated[str | None, typer.Option()] = None,
    port: Annotated[int | None, typer.Option()] = None,
) -> None:
    settings = Settings()
    uvicorn.run(
        "glm.api.app:create_app",
        factory=True,
        host=host or settings.host,
        port=port or settings.port,
        proxy_headers=False,
        timeout_graceful_shutdown=int(settings.shutdown_grace_seconds),
    )


@app.command()
def worker() -> None:
    logging.basicConfig(level=logging.INFO)

    async def main() -> None:
        registry = DatabaseRegistry(Settings())
        worker = Worker(registry)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop)
        try:
            await worker.run()
        except HandlerDidNotStop as exc:
            logging.critical("%s", exc)
            os._exit(1)
        finally:
            await registry.close()

    asyncio.run(main())


for module in modules("glm.cli.commands"):
    if hasattr(module, "app"):
        app.add_typer(module.app, name=getattr(module, "name", module.__name__.rsplit(".", 1)[-1]))
