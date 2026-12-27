"""Polling and gateway process, plus non-receiving account check."""

import asyncio
import signal
from typing import Annotated

import typer

from glm.channels.runner import run as run_channels
from glm.channels.service import runtime
from glm.cli.commands.channel import check
from glm.cli.common import run as invoke
from glm.db.registry import DatabaseRegistry

app = typer.Typer(no_args_is_help=True)
app.command()(check)


@app.command()
def run(account: Annotated[list[str] | None, typer.Option()] = None) -> None:
    async def operation(reg: DatabaseRegistry) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run_channels(runtime(reg), account or [], stop)

    invoke(operation)
