"""Chat profile inspection/tests and immutable embedding-model downloads."""

import asyncio

import typer

from glm.db.models import fetch as fetch_model

app = typer.Typer(help="List and test chat profiles, or fetch verified embedding models.")


@app.command()
def fetch() -> None:
    typer.echo(asyncio.run(fetch_model()))


@app.command("list")
def list_profiles() -> None:
    from glm.cli.common import run
    from glm.llm.profiles import Profiles

    async def operation(registry):
        return await Profiles().listing()

    run(operation)


@app.command("test")
def test_profile(profile: str) -> None:
    import time

    from glm.cli.common import run
    from glm.llm.base import Options, Turn, complete
    from glm.llm.profiles import Profiles

    async def operation(registry):
        profiles = Profiles()
        name, selected = await profiles.resolve(profile)
        started = time.perf_counter()
        async with asyncio.timeout(profiles.settings.model_timeout):
            answer = await complete(
                profiles.build(selected),
                "Reply only with OK. Do not use tools.",
                [Turn(role="user", content="Reply with OK.")],
                Options(max_output_tokens=16, effort=selected.effort),
            )
        return {
            "profile": name,
            "text": answer,
            "latency_ms": (time.perf_counter() - started) * 1000,
        }

    run(operation)
