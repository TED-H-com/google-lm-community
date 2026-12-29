"""Read audit inspection through the owner's local registry."""

from datetime import UTC, datetime
from typing import Annotated, Any

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.store.read_audit import recent

app = typer.Typer(help="Inspect notebook audit records.")


@app.command()
def reads(
    slug: str,
    since: Annotated[str | None, typer.Option(help="ISO 8601 timestamp (default zone UTC)")] = None,
    token: Annotated[str | None, typer.Option(help="Token name")] = None,
    limit: Annotated[int, typer.Option(min=1)] = 50,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List the latest MCP and /ctx reads / 列出最近的 MCP 與 /ctx 讀取紀錄。"""
    try:
        start = datetime.fromisoformat(since) if since is not None else None
    except ValueError:
        raise typer.BadParameter("Expected ISO 8601", param_hint="--since") from None
    if start:
        start = start.astimezone(UTC) if start.tzinfo else start.replace(tzinfo=UTC)

    async def operation(reg: DatabaseRegistry) -> list[dict[str, Any]] | None:
        async with reg.connection(slug) as conn:
            records = await recent(conn, since=start, token=token, limit=limit)
        if json_output:
            return records
        for row in records:
            actor = f"token={row['token_name']!r}" if row["token_id"] else "owner"
            typer.echo(
                f"{row['created_at'].isoformat()} {actor} {row['surface']} "
                f"{row['operation']} {row['outcome']} {row['source_count']} "
                + " ".join(row["source_ids"])
            )
        return None

    run(operation)
