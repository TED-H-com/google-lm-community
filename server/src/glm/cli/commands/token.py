"""Notebook token management; create prints the plaintext token exactly once."""

from typing import Annotated

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import AccessToken, CreatedToken, Page, TokenCreate
from glm.store import audit, publish_control, tokens

app = typer.Typer(
    help="Create, list or revoke notebook bearer tokens; "
    "ingest is exclusive and requires --producer."
)


@app.command()
def create(
    slug: str,
    name: str = "cli",
    scope: Annotated[
        list[str] | None,
        typer.Option(help="Repeat for read/write/jobs/tokens/joplin, or use ingest alone."),
    ] = None,
    producer: Annotated[
        str | None, typer.Option(help="Namespace required for exclusive ingest scope.")
    ] = None,
) -> None:
    async def operation(reg: DatabaseRegistry) -> CreatedToken:
        async with reg.connection(slug) as conn, transaction(conn):
            result = await tokens.create(
                conn, TokenCreate(name=name, scopes=scope or ["read"], producer=producer)
            )
            await audit.append(
                conn, "user:cli", "token.create", target_kind="token", target_id=result.record.id
            )
            return result

    run(operation)


@app.command("list")
def list_tokens(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> Page[AccessToken]:
        async with reg.connection(slug) as conn:
            return await tokens.list_tokens(conn)

    run(operation)


@app.command()
def revoke(
    slug: str,
    token_id: Annotated[str | None, typer.Argument()] = None,
    producer: Annotated[
        str | None, typer.Option(help="Revoke every token in this producer namespace.")
    ] = None,
) -> None:
    if bool(token_id) == bool(producer):
        raise typer.BadParameter("Supply a token ID or --producer, exclusively")

    async def operation(reg: DatabaseRegistry) -> AccessToken | None:
        async with reg.connection(slug) as conn, transaction(conn):
            if producer:
                await publish_control.revoke(conn, producer, "user:cli")
                return None
            assert token_id is not None
            result, changed = await tokens.revoke_grant(conn, token_id)
            if result is None:
                raise KeyError(token_id)
            if changed:
                await audit.append(
                    conn, "user:cli", "token.revoke", target_kind="token", target_id=token_id
                )
            return result

    run(operation)
