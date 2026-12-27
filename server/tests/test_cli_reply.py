import json
import sys
from pathlib import Path

import pytest

from glm.llm import cli
from glm.llm.base import Delta, Final, ModelError, Options, Turn
from glm.llm.reply_gate import MARK, RULE
from glm.llm.settings import ModelSettings

ANSWER = "筆記本中的來源沒有說明 Cedar 簽章金鑰的輪替頻率。"
USAGE = {"input_tokens": 4, "cache_read_input_tokens": 20, "output_tokens": 7}


def text(piece: str) -> dict:
    delta = {"type": "text_delta", "text": piece}
    return {"type": "stream_event", "event": {"type": "content_block_delta", "delta": delta}}


def block(kind: str) -> dict:
    start = {"type": "content_block_start", "content_block": {"type": kind}}
    return {"type": "stream_event", "event": start}


def result(reply: str = "") -> dict:
    return {"type": "result", "result": reply, "usage": USAGE}


def runner(tmp_path: Path, monkeypatch, name: str, runs: list[list[dict]]) -> cli.CLIModel:
    """A stand-in for the CLI: plays one prepared list of events per run and records each run."""
    plan, log, binary = tmp_path / "plan.json", tmp_path / "log.jsonl", tmp_path / name
    plan.write_text(json.dumps(runs))
    binary.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
log = Path({str(log)!r})
done = len(log.read_text().splitlines()) if log.exists() else 0
files = {{p.name: p.read_text(encoding="utf-8") for p in Path(".").iterdir() if p.is_file()}}
with log.open("a") as out:
    out.write(json.dumps({{"argv": sys.argv, "files": files, "prompt": sys.stdin.read()}}) + "\\n")
for event in json.loads(Path({str(plan)!r}).read_text())[done]:
    print(json.dumps(event), flush=True)
""")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda _: str(binary))
    return cli.CLIModel(name, "test-model", ModelSettings(cli_temp_dir=tmp_path / "scratch"))


async def ask(model: cli.CLIModel) -> list[Delta | Final]:
    turns = [Turn(role="user", content="question")]
    return [event async for event in model.stream("instructions", turns, Options())]


def runs(tmp_path: Path) -> list[dict]:
    return [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()]


async def test_the_claude_runner_is_told_how_to_start_and_the_line_is_cut(
    tmp_path: Path, monkeypatch
) -> None:
    events = [text("@@" + MARK), text("\n" + ANSWER[:9]), text(ANSWER[9:]), result()]
    model = runner(tmp_path, monkeypatch, "claude", [events])
    seen = await ask(model)
    assert seen[:2] == [Delta(ANSWER[:9]), Delta(ANSWER[9:])]
    assert isinstance(seen[-1], Final) and seen[-1].text == ANSWER
    assert seen[-1].usage is not None and seen[-1].usage.input_tokens == 24
    (run,) = runs(tmp_path)
    assert run["files"]["system-prompt.txt"] == "instructions\n\n" + RULE
    assert run["prompt"] == "question"


async def test_a_run_without_a_reply_is_repeated_once_and_nobody_sees_it(
    tmp_path: Path, monkeypatch
) -> None:
    bad = [text("明 Wednesday, "), text("November 25, 2026"), result()]
    good = [text(MARK + "\n" + ANSWER), result()]
    model = runner(tmp_path, monkeypatch, "claude", [bad, good])
    seen = await ask(model)
    assert seen[0] == Delta(ANSWER) and len(seen) == 2
    final = seen[-1]
    assert isinstance(final, Final) and final.text == ANSWER
    # Both runs were paid for.
    assert final.usage is not None
    assert (final.usage.input_tokens, final.usage.output_tokens) == (48, 14)
    assert (final.usage.uncached_input_tokens, final.usage.cache_read_input_tokens) == (8, 40)
    assert final.usage.cache_creation_input_tokens is None
    assert len(runs(tmp_path)) == 2


@pytest.mark.parametrize("reply", ["啊<br>", MARK + "\n", ""])
async def test_two_runs_without_a_reply_are_an_error(tmp_path: Path, monkeypatch, reply) -> None:
    events = [text(reply), result()] if reply else [result()]
    model = runner(tmp_path, monkeypatch, "claude", [events, events])
    seen: list[Delta | Final] = []
    with pytest.raises(ModelError) as raised:
        async for event in model.stream("s", [Turn(role="user", content="q")], Options()):
            seen.append(event)
    assert raised.value.code == "cli_malformed"
    assert seen == []
    assert len(runs(tmp_path)) == 2


async def test_text_before_thinking_is_not_part_of_the_reply(tmp_path: Path, monkeypatch) -> None:
    events = [
        block("text"),
        text("th"),
        block("thinking"),
        block("text"),
        text(MARK + "\n" + ANSWER),
        result(),
    ]
    seen = await ask(runner(tmp_path, monkeypatch, "claude", [events]))
    assert isinstance(seen[-1], Final)
    assert seen == [Delta(ANSWER), Final(ANSWER, "end_turn", seen[-1].usage)]


async def test_a_long_reply_without_the_line_is_shown_as_it_is(tmp_path: Path, monkeypatch) -> None:
    body = ANSWER * 20
    events = [text(body[:300]), text(body[300:]), result()]
    seen = await ask(runner(tmp_path, monkeypatch, "claude", [events]))
    assert "".join(e.text for e in seen if isinstance(e, Delta)) == body
    assert isinstance(seen[-1], Final) and seen[-1].text == body
    assert len(runs(tmp_path)) == 1


async def test_a_reply_that_arrives_only_in_the_result_is_treated_the_same(
    tmp_path: Path, monkeypatch
) -> None:
    seen = await ask(
        runner(tmp_path, monkeypatch, "claude", [[result("@@" + MARK + "\n" + ANSWER)]])
    )
    assert isinstance(seen[-1], Final)
    assert seen == [Delta(ANSWER), Final(ANSWER, "end_turn", seen[-1].usage)]


async def test_other_runners_are_left_alone(tmp_path: Path, monkeypatch) -> None:
    done = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
    seen = await ask(runner(tmp_path, monkeypatch, "codex", [[done, result()]]))
    assert seen[0] == Delta("ok") and isinstance(seen[-1], Final) and seen[-1].text == "ok"
    (run,) = runs(tmp_path)
    assert MARK not in run["prompt"] and MARK not in " ".join(run["argv"])


@pytest.mark.parametrize("format", ["markdown", "page"])
async def test_marker_never_reaches_plans_stored_answers_titles_or_pages(
    db, tmp_path: Path, monkeypatch, format
) -> None:
    from answer_data import seed

    from glm.answer.service import Answers
    from glm.answer.types import MessageRequest
    from glm.db.sql import transaction
    from glm.llm.profiles import Profiles
    from glm.pages.service import PageAnswers
    from glm.store import chat

    source = "Trees 🌿𠮷 reduce heat."
    await seed(db.registry, db.slug, [("Trees", source)])
    settings = tmp_path / "models.toml"
    settings.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n')
    profiles = Profiles(ModelSettings(models_file=settings))
    plan = json.dumps({"query": "Trees heat", "translation": "樹木降溫"})
    citation = "[[P1]]" if format == "page" else "[1]"
    answer = ("# Cooling\n## Evidence\n" if format == "page" else "") + source + " " + citation
    answer += (
        "\n<glm-meta>"
        + json.dumps({"evidence": "grounded", "quotes": [{"marker": 1, "quote": source}]})
        + "</glm-meta>"
    )
    model = runner(
        tmp_path,
        monkeypatch,
        "claude",
        [
            [text("noise" + MARK + "\n" + reply), result()]
            for reply in (plan, answer, "Cooling 🌿𠮷")
        ],
    )
    monkeypatch.setattr(profiles, "build", lambda _: model)
    base = Answers(db.registry, profiles)
    service = PageAnswers(base) if format == "page" else base
    async with db.connection() as conn, transaction(conn):
        tid = (await chat.create_thread(conn)).id
    prepared = await service.prepare(
        db.slug, tid, MessageRequest(content="Trees heat", format=format)
    )
    events = [event async for event in service.events(prepared)]
    assert not any(event.name == "error" for event in events)
    assert MARK not in json.dumps([event.data for event in events])
    message = next(event.data["message"] for event in events if event.name == "message.completed")
    async with db.connection() as conn:
        stored = await chat.get_message(conn, message["id"])
        title = (await chat.get_thread(conn, tid)).title
        trace = await chat.get_trace(conn, stored.id)
    assert stored.status == "completed" and stored.format == format
    assert stored.citations[0].quote == source
    assert stored.citations[0].char_end == len(source)
    assert MARK not in stored.model_dump_json() and MARK not in json.dumps(trace)
    assert trace["planning"]["status"] == "expanded"
    assert title == "Cooling 🌿𠮷"
    assert len(runs(tmp_path)) == 3


async def test_short_unmarked_generation_is_stored_as_failed(
    db, tmp_path: Path, monkeypatch
) -> None:
    from answer_data import seed

    from glm.answer.service import Answers
    from glm.answer.types import MessageRequest
    from glm.db.sql import transaction
    from glm.dto import SourcePatch
    from glm.llm.profiles import Profiles
    from glm.store import chat, sources

    records = await seed(db.registry, db.slug, [("Trees", "Trees reduce heat.")])
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, records[0][0].id, SourcePatch(metadata={"han_ratio": 0.0}))
        tid = (await chat.create_thread(conn)).id
    settings = tmp_path / "models.toml"
    settings.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n')
    profiles = Profiles(ModelSettings(models_file=settings))
    model = runner(tmp_path, monkeypatch, "claude", [[text("啊<br>"), result()]] * 2)
    monkeypatch.setattr(profiles, "build", lambda _: model)
    service = Answers(db.registry, profiles)
    prepared = await service.prepare(db.slug, tid, MessageRequest(content="Trees heat"))
    events = [event async for event in service.events(prepared)]
    assert not any(event.name == "delta" for event in events)
    error = next(event.data for event in events if event.name == "error")
    assert error["code"] == "cli_malformed"
    async with db.connection() as conn:
        stored = await chat.get_message(conn, error["message"]["id"])
    assert stored.status == "failed" and stored.content == ""
    assert len(runs(tmp_path)) == 2


async def test_stream_is_released_before_the_runner_finishes(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from contextlib import aclosing

    release = tmp_path / "release"
    binary = tmp_path / "claude"
    binary.write_text(f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
sys.stdin.read()
print(json.dumps({text(MARK + chr(10) + "First 🌿𠮷")!r}), flush=True)
deadline = time.monotonic() + 20
while not Path({str(release)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
print(json.dumps({text(" second")!r}), flush=True)
print(json.dumps({result()!r}), flush=True)
""")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda _: str(binary))
    model = cli.CLIModel("claude", "test", ModelSettings(cli_temp_dir=tmp_path / "scratch"))
    # The child cannot finish until the caller receives the first delta.
    async with aclosing(model.stream("s", [Turn(role="user", content="q")], Options())) as stream:
        async with asyncio.timeout(10):
            assert await anext(stream) == Delta("First 🌿𠮷")
        release.touch()
        rest = [event async for event in stream]
    assert rest[0] == Delta(" second")
    assert isinstance(rest[-1], Final) and rest[-1].text == "First 🌿𠮷 second"
