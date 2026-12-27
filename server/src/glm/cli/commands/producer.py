"""Owner-only, local publisher controls."""

from typing import Annotated, Literal

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.store import publish_control

app = typer.Typer(help="Set publisher storage caps or release owner holds.")


@app.command()
def limits(
    slug: str,
    producer: str,
    max_stored_mb: Annotated[
        float,
        typer.Option(
            min=0.000001,
            max=1048576,
            help="Approximate retained storage cap in MiB for this producer.",
        ),
    ],
) -> None:
    async def operation(reg: DatabaseRegistry) -> None:
        async with reg.connection(slug) as conn, transaction(conn):
            await publish_control.configure(
                conn, producer, int(max_stored_mb * 1024 * 1024), "user:cli"
            )

    run(operation)


@app.command()
def release(
    slug: str,
    producer: str,
    doc_key: str,
    expected_version: Annotated[int, typer.Option(min=1)],
    mode: Annotated[str, typer.Option(help="resume for a live source; recreate after deletion.")],
) -> None:
    if mode not in {"resume", "recreate"}:
        raise typer.BadParameter("Mode must be resume or recreate")
    release_mode: Literal["resume", "recreate"] = "resume" if mode == "resume" else "recreate"

    async def operation(reg: DatabaseRegistry) -> None:
        async with reg.connection(slug) as conn, transaction(conn):
            await publish_control.release(
                conn,
                producer,
                doc_key,
                expected_version,
                release_mode,
                "user:cli",
            )

    run(operation)


@app.command()
def attest(
    slug: str,
    producer: str,
    allow: Annotated[
        bool,
        typer.Option("--allow", help="Allow this producer to attest approvals."),
    ] = False,
    revoke: Annotated[
        bool,
        typer.Option("--revoke", help="Revoke this producer's attestation capability."),
    ] = False,
) -> None:
    if allow == revoke:
        raise typer.BadParameter("Supply exactly one of --allow or --revoke")

    async def operation(reg: DatabaseRegistry) -> None:
        async with reg.connection(slug) as conn, transaction(conn):
            await publish_control.configure(conn, producer, None, "user:cli", can_attest=allow)

    run(operation)
