"""Channel management (owner CLI); no platform receives during accounts/check."""

import asyncio
import re
from typing import Annotated, Any

import typer

from glm.channels.service import runtime
from glm.channels.settings import accounts as configured
from glm.channels.types import Notification, Role
from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.store import audit, jobs
from glm.store import channels as store

app = typer.Typer(no_args_is_help=True)


def _unhealthy(result: Any) -> bool:
    items = result if isinstance(result, list) else [result]
    return any(not (isinstance(item, dict) and item.get("healthy") is True) for item in items)


@app.command()
def accounts() -> None:
    async def operation(reg: DatabaseRegistry):
        return [
            {"name": name, "channel": account.channel, "mode": account.mode}
            for name, account in configured().items()
        ]

    run(operation)


@app.command()
def check(
    account: Annotated[str | None, typer.Option("--account")] = None,
    chat: Annotated[str | None, typer.Option("--chat")] = None,
    notebook: Annotated[str | None, typer.Option("--notebook")] = None,
) -> None:
    async def checked(reg: DatabaseRegistry) -> Any:
        service = runtime(reg)
        if account:
            return await service.self_test(account, chat=chat, slug=notebook)
        names = list(configured(service.settings))
        if chat and len(names) == 1:
            return await service.self_test(names[0], chat=chat, slug=notebook)
        if chat:
            raise typer.BadParameter("Specify --account when testing a paired --chat")
        return await asyncio.gather(*(service.self_test(name, limit=2.0) for name in names))

    printed: dict[str, Any] = {}

    async def operation(reg: DatabaseRegistry) -> Any:
        printed["result"] = await checked(reg)
        return printed["result"]

    run(operation)
    if _unhealthy(printed.get("result")):
        raise typer.Exit(1)


@app.command()
def pair(
    slug: str, account: Annotated[str, typer.Option()], role: Role = "reader", ttl: str = "15m"
) -> None:
    match = re.fullmatch(r"(\d+)([smh])", ttl)
    if not match:
        raise typer.BadParameter("TTL must look like 15m, 1h or 60s")
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if not 60 <= seconds <= 86400:
        raise typer.BadParameter("TTL must be between 60 seconds and 24 hours")

    async def operation(reg: DatabaseRegistry):
        runtime(reg).account(account)
        async with reg.connection(slug) as conn, transaction(conn):
            code = await store.pair_code(conn, account, role, seconds)
            await audit.append(
                conn,
                "user:cli",
                "channel.pair_create",
                target_kind="channel_pairing",
                target_id=account,
                detail={"account": account, "role": role, "ttl_seconds": seconds},
            )
            return code

    run(operation)


@app.command()
def bind(
    slug: str,
    account: Annotated[str, typer.Option()],
    chat: Annotated[str, typer.Option()],
    role: Role = "reader",
    title: str = "",
) -> None:
    async def operation(reg: DatabaseRegistry):
        service = runtime(reg)
        config = service.account(account)
        async with reg.connection(slug) as conn, transaction(conn):
            result = await store.bind(conn, account, config.channel, chat, title, role)
            await audit.append(
                conn,
                "user:cli",
                "channel.bind",
                target_kind="channel_binding",
                target_id=result.id,
                detail={"account": account, "chat_id": chat, "role": role},
            )
        await service.propagate_selection(slug, result)
        return result

    run(operation)


@app.command()
def bindings(slug: str) -> None:
    async def operation(reg: DatabaseRegistry):
        async with reg.connection(slug) as conn:
            return await store.bindings(conn)

    run(operation)


@app.command()
def unbind(slug: str, binding: str) -> None:
    async def operation(reg: DatabaseRegistry):
        service = runtime(reg)
        async with reg.connection(slug) as conn, transaction(conn):
            target = await store.binding(conn, binding)
            await store.unbind(conn, binding)
            await audit.append(
                conn,
                "user:cli",
                "channel.unbind",
                target_kind="channel_binding",
                target_id=binding,
            )
        service._evict_chat_cache(target.account, target.chat_id)
        return {"unbound": binding}

    run(operation)


@app.command()
def notify(
    slug: str,
    body: Annotated[str, typer.Option()],
    title: str = "",
    target: str = "all",
    kind: str = "test",
    link: str | None = None,
    dedupe_key: str | None = None,
) -> None:
    value = Notification.model_validate(
        dict(target=target, kind=kind, title=title, body_markdown=body, link=link)
    )

    async def operation(reg: DatabaseRegistry):
        async with reg.connection(slug) as conn, transaction(conn):
            return await jobs.enqueue(
                conn, "channel.notify", value.model_dump(), dedupe_key=dedupe_key
            )

    run(operation)
