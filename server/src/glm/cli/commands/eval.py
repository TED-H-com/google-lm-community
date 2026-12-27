"""Evaluation CLI group (`glm eval`)."""

import json
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from glm.cli.common import output, run
from glm.db.registry import DatabaseRegistry
from glm.evaluate.build import build as build_notebook
from glm.evaluate.dataset import Dataset
from glm.evaluate.results import compare as compare_results
from glm.evaluate.results import report as render_report
from glm.evaluate.runners import AnswerContextMode, run_answers, run_retrieval

name = "eval"
app = typer.Typer(
    no_args_is_help=True,
    help="Build the evaluation notebook, measure retrieval and answers, and compare baselines.",
)


def _load_dataset(eval_root: Path | None, documents: list[str] | None) -> Dataset:
    ds = Dataset(eval_root)
    return ds.subset(documents) if documents else ds


@app.command("check")
def check_dataset(
    eval_root: Annotated[Path | None, typer.Option("--eval-root")] = None,
) -> None:
    ds = Dataset(eval_root)
    counts = ds.check()
    output({**counts, "fingerprint": ds.fingerprint()})


@app.command("build")
def build_cmd(
    notebook: str,
    eval_root: Annotated[Path | None, typer.Option("--eval-root")] = None,
    document: Annotated[list[str] | None, typer.Option("--document")] = None,
) -> None:
    ds = _load_dataset(eval_root, document)

    async def operation(reg: DatabaseRegistry) -> dict[str, Any]:
        return await build_notebook(reg, notebook, ds)

    run(operation)


@app.command("retrieval")
def retrieval_cmd(
    notebook: str,
    output_path: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    eval_root: Annotated[Path | None, typer.Option("--eval-root")] = None,
    document: Annotated[list[str] | None, typer.Option("--document")] = None,
    variant: Annotated[list[str] | None, typer.Option("--variant")] = None,
    live_plan: Annotated[bool, typer.Option("--live-plan")] = False,
    fresh_output: Annotated[
        bool, typer.Option("--fresh-output", help="Require a new output and journal.")
    ] = False,
    sample: Annotated[int | None, typer.Option("--sample")] = None,
    category: Annotated[str | None, typer.Option("--category")] = None,
) -> None:
    if fresh_output and output_path is None:
        raise typer.BadParameter("--fresh-output requires --output")
    ds = _load_dataset(eval_root, document)

    async def operation(reg: DatabaseRegistry) -> dict[str, Any]:
        return await run_retrieval(
            reg,
            notebook,
            ds,
            output=output_path,
            variants=variant or None,
            live_plan=live_plan,
            fresh_output=fresh_output,
            sample=sample,
            category=category,
        )

    run(operation)


@app.command("answers")
def answers_cmd(
    notebook: str,
    model: Annotated[str, typer.Option("--model")],
    output_path: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    eval_root: Annotated[Path | None, typer.Option("--eval-root")] = None,
    document: Annotated[list[str] | None, typer.Option("--document")] = None,
    sample: Annotated[int | None, typer.Option("--sample")] = None,
    category: Annotated[str | None, typer.Option("--category")] = None,
    context_mode: Annotated[
        str, typer.Option("--context-mode", help="auto, retrieval, or full")
    ] = "auto",
) -> None:
    if context_mode not in ("auto", "retrieval", "full"):
        raise typer.BadParameter("Choose auto, retrieval, or full", param_hint="--context-mode")
    if sample is not None and category is not None:
        raise typer.BadParameter("Specify at most one of --sample or --category")
    ds = _load_dataset(eval_root, document)
    target = output_path or Path(f"eval-answers-{notebook}-{model}.json")

    async def operation(reg: DatabaseRegistry) -> dict[str, Any]:
        return await run_answers(
            reg,
            notebook,
            ds,
            model=model,
            output=target,
            context_mode=cast(AnswerContextMode, context_mode),
            sample=sample,
            category=category,
        )

    run(operation)


@app.command("compare")
def compare_cmd(
    base: Path,
    new: Path,
    thresholds: Annotated[Path | None, typer.Option("--thresholds")] = None,
) -> None:
    base_data = json.loads(base.read_text(encoding="utf-8"))
    new_data = json.loads(new.read_text(encoding="utf-8"))
    if thresholds is None:
        default_path = Dataset().directory / "baselines/thresholds.json"
        thresholds_data = (
            json.loads(default_path.read_text(encoding="utf-8"))
            if default_path.is_file()
            else {"rules": []}
        )
    else:
        thresholds_data = json.loads(thresholds.read_text(encoding="utf-8"))
    markdown, failed = compare_results(base_data, new_data, thresholds_data)
    typer.echo(markdown, nl=False)
    if failed:
        raise typer.Exit(1)


@app.command("report")
def report_cmd(
    result: Path,
    output_path: Annotated[Path | None, typer.Option("--output", "-o")] = None,
) -> None:
    data = json.loads(result.read_text(encoding="utf-8"))
    markdown = render_report(data)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")
    typer.echo(markdown, nl=False)
