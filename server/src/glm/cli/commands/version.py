import json
from typing import Annotated

import typer

from glm.ops.version import identity

app = typer.Typer(invoke_without_command=True)


@app.callback()
def version(
    json_: Annotated[bool, typer.Option("--json", help="Format output as JSON.")] = True,
) -> None:
    """Print package, commit and web build identity."""
    info = identity()
    if json_:
        typer.echo(json.dumps(info, indent=2))
    else:
        typer.echo(f"{info['version']} ({info['commit']})")
