"""Cloud notebook lifecycle CLI. Destructive deletion deliberately lives only here."""

from typing import Annotated

import typer

from glm.cli.common import run
from glm.cloud.errors import operation_errors
from glm.cloud.files import PrivateFiles
from glm.cloud.models import CloudError, require_owned
from glm.cloud.service import CloudService
from glm.db import registry_file
from glm.db.registry import DatabaseRegistry

app = typer.Typer(help="Manage Always Free 26ai cloud notebook databases.")


def service(reg: DatabaseRegistry) -> CloudService:
    return CloudService(reg, progress=lambda message: typer.echo(message, err=True))


@app.command()
def profiles() -> None:
    run(lambda reg: service(reg).profiles())


@app.command("list")
def list_databases(
    profile: Annotated[str | None, typer.Option()] = None,
    all_compartments: Annotated[bool, typer.Option()] = False,
) -> None:
    run(lambda reg: service(reg).databases(profile, all_compartments))


@app.command()
def create(
    slug: str,
    profile: Annotated[str, typer.Option()],
    title: Annotated[str | None, typer.Option()] = None,
    embedding: Annotated[str, typer.Option()] = "oracle_onnx",
    compartment: Annotated[str | None, typer.Option()] = None,
    service_: Annotated[str, typer.Option("--service")] = "tp",
    dry_run: Annotated[bool, typer.Option()] = False,
) -> None:
    run(
        lambda reg: service(reg).create(
            slug,
            profile,
            title=title,
            embedding=embedding,
            compartment=compartment,
            service=service_,
            dry_run=dry_run,
        )
    )


@app.command()
def status(slug: Annotated[str | None, typer.Argument()] = None) -> None:
    run(lambda reg: service(reg).status(slug))


@app.command()
def start(
    slug: str,
    allow_paid: Annotated[
        bool,
        typer.Option("--allow-paid", help="Start a database the provider says is not Always Free."),
    ] = False,
) -> None:
    run(lambda reg: service(reg).change_state(slug, "start", allow_paid=allow_paid))


@app.command()
def stop(slug: str) -> None:
    run(lambda reg: service(reg).change_state(slug, "stop"))


@app.command()
def wallet(slug: str) -> None:
    run(lambda reg: service(reg).wallet(slug))


@app.command()
def delete(slug: str, confirm_database_name: Annotated[str, typer.Option()]) -> None:
    """Permanently terminate a tagged database and remove its managed local credentials."""

    async def operation(reg: DatabaseRegistry) -> dict[str, str]:
        cloud = service(reg)
        files = PrivateFiles(cloud.settings.cloud_config_dir, slug)
        with operation_errors(files), files.lock():
            api, database, config = await cloud.registered(slug)
            require_owned(database, slug)
            if database.db_name != confirm_database_name:
                raise CloudError("Database name confirmation does not match exactly")
            if config.wallet_dir != str(files.wallet) or config.password_file != str(
                files.secrets / "app_password"
            ):
                raise CloudError(
                    "Delete requires the managed credential layout; refusing unrelated local files"
                )
            if database.lifecycle_state not in {"TERMINATING", "TERMINATED"}:
                await api.terminate(database.id, slug, confirm_database_name)
                database = await api.get(database.id)
            await cloud.wait(api, database, slug, "TERMINATED")
            # Retain the registry until cleanup succeeds, so interrupted cleanup can be retried.
            files.remove()
            registry_file.update(reg.settings.databases_file, slug, None, expected=config)
            return {"slug": slug, "state": "TERMINATED"}

    run(operation)
