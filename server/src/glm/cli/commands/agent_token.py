"""Shared agent credential CLI across configured notebooks."""

import asyncio
import json
from datetime import datetime
from typing import Annotated, Any

import typer

from glm.api.errors import APIError
from glm.auth.agent_tokens import (
    AgentGrantCopy,
    AgentGrantSpec,
    AgentTokenCreate,
    AgentTokenCreated,
    copy_agent_grant,
    create_agent_token,
    list_agent_grants,
    revoke_agent_grant_single,
    revoke_agent_grants_all,
)
from glm.cli.common import SESSION_LIMIT_MESSAGE, output
from glm.db.registry import DatabaseRegistry
from glm.db.sql import session_limit
from glm.dto import CredentialKind

name = "agent-token"
app = typer.Typer(
    help="Create, grant, inspect or revoke shared agent credentials across notebooks."
)


def _run_checked(operation) -> None:
    async def invoke() -> Any:
        reg = DatabaseRegistry()
        try:
            return await operation(reg)
        finally:
            await reg.close()

    try:
        result = asyncio.run(invoke())
    except APIError as exc:
        if session_limit(exc):
            typer.echo(f"Error: {SESSION_LIMIT_MESSAGE}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"Error ({exc.problem.code}): {exc.problem.detail}", err=True)
        raise typer.Exit(1) from exc
    except Exception as exc:
        message = SESSION_LIMIT_MESSAGE if session_limit(exc) else str(exc)
        typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(1) from exc

    if result is not None:
        if isinstance(result, AgentTokenCreated) and result._session_limit:
            from fastapi.encoders import jsonable_encoder

            partial = json.dumps(
                jsonable_encoder(result), ensure_ascii=False, separators=(",", ":")
            )
            typer.echo(f"Error: {SESSION_LIMIT_MESSAGE}; partial result: {partial}", err=True)
            raise typer.Exit(1)
        output(result)
        if hasattr(result, "complete") and not result.complete:
            raise typer.Exit(1)


@app.command()
def create(
    name: Annotated[str, typer.Option(help="Default token name.")] = "cli",
    notebook: Annotated[
        list[str] | None,
        typer.Option(help="Target notebook slug; repeat for multiple notebooks."),
    ] = None,
    scope: Annotated[
        list[str] | None,
        typer.Option(help="Repeat for read/write/jobs/tokens/joplin, or use ingest."),
    ] = None,
    kind: Annotated[
        CredentialKind,
        typer.Option(help="Credential class: standard or publisher."),
    ] = "standard",
    producer: Annotated[
        str | None,
        typer.Option(help="Publisher namespace required for publisher credentials."),
    ] = None,
    expires_at: Annotated[
        datetime | None,
        typer.Option(help="Optional ISO-8601 expiry timestamp in UTC."),
    ] = None,
    grants_json: Annotated[
        str | None,
        typer.Option(
            "--grants-json",
            help="JSON array of per-notebook grant objects instead of --notebook.",
        ),
    ] = None,
) -> None:
    if bool(notebook) == bool(grants_json):
        raise typer.BadParameter("Supply --notebook or --grants-json, exclusively")

    effective_kind: CredentialKind = (
        "publisher" if (kind == "publisher" or producer is not None) else "standard"
    )
    if grants_json is not None:
        try:
            raw_grants = json.loads(grants_json)
            if not isinstance(raw_grants, list):
                raise ValueError("grants-json must be a JSON array")
            specs = [AgentGrantSpec.model_validate(item) for item in raw_grants]
        except Exception as exc:
            raise typer.BadParameter(f"Invalid --grants-json: {exc}") from exc
    else:
        assert notebook is not None
        default_scopes = ["ingest"] if effective_kind == "publisher" else ["read"]
        specs = [
            AgentGrantSpec(
                notebook=nb,
                name=name,
                scopes=scope or default_scopes,
                expires_at=expires_at,
                producer=producer,
            )
            for nb in notebook
        ]

    try:
        request = AgentTokenCreate(name=name, kind=effective_kind, grants=specs)
    except Exception as exc:
        raise typer.BadParameter(str(exc)) from exc

    async def operation(reg: DatabaseRegistry):
        return await create_agent_token(reg, request, "user:cli")

    _run_checked(operation)


@app.command()
def grant(
    token_id: Annotated[str, typer.Argument(help="Existing 26-character token ULID.")],
    copy_from: Annotated[str, typer.Option("--from", help="Source notebook with active grant.")],
    to_notebook: Annotated[str, typer.Option("--to", help="Destination notebook slug.")],
    name: Annotated[str, typer.Option(help="Local token name in the destination.")] = "cli",
    scope: Annotated[
        list[str] | None,
        typer.Option(help="Destination scopes; repeat as needed."),
    ] = None,
    producer: Annotated[
        str | None,
        typer.Option(help="Destination producer namespace for publisher credentials."),
    ] = None,
    expires_at: Annotated[
        datetime | None,
        typer.Option(help="Optional destination expiry timestamp in UTC."),
    ] = None,
) -> None:
    default_scopes = ["ingest"] if producer is not None else ["read"]
    try:
        request = AgentGrantCopy(
            copy_from=copy_from,
            name=name,
            scopes=scope or default_scopes,
            expires_at=expires_at,
            producer=producer,
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc)) from exc

    async def operation(reg: DatabaseRegistry):
        _, record = await copy_agent_grant(reg, token_id, to_notebook, request, "user:cli")
        return record

    _run_checked(operation)


@app.command()
def grants(
    token_id: Annotated[str, typer.Argument(help="26-character token ULID to inspect.")],
) -> None:
    async def operation(reg: DatabaseRegistry):
        return await list_agent_grants(reg, token_id)

    _run_checked(operation)


@app.command()
def revoke(
    token_id: Annotated[str, typer.Argument(help="26-character token ULID to revoke.")],
    notebook: Annotated[
        str | None,
        typer.Option(help="Revoke in this single notebook."),
    ] = None,
    all_notebooks: Annotated[
        bool,
        typer.Option("--all", help="Revoke across all configured notebooks."),
    ] = False,
) -> None:
    if bool(notebook) == bool(all_notebooks):
        raise typer.BadParameter("Supply --notebook or --all, exclusively")

    async def operation(reg: DatabaseRegistry):
        if all_notebooks:
            return await revoke_agent_grants_all(reg, token_id, "user:cli")
        assert notebook is not None
        return await revoke_agent_grant_single(reg, token_id, notebook, "user:cli")

    _run_checked(operation)
