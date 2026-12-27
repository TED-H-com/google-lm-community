import typer

from glm.learn import cli

app = typer.Typer(
    help="Show retrieval recall and reciprocal-rank history.", invoke_without_command=True
)


@app.callback()
def quality(slug: str) -> None:
    cli.listing(slug, "quality")
