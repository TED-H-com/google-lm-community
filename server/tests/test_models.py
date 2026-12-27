import asyncio
import json
import os
import sys
import tomllib
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from markdown_it import MarkdownIt

from glm.answer.prompt import TRAILER, TrailerFilter
from glm.llm import cli
from glm.llm.anthropic import AnthropicModel
from glm.llm.base import Delta, Final, ModelError, Options, Turn
from glm.llm.openai_compat import OpenAICompatModel
from glm.llm.profiles import Profiles
from glm.llm.reply_gate import RULE
from glm.llm.settings import ModelSettings


@pytest.mark.parametrize("stop", ["end_turn", "refusal"])
async def test_anthropic_sdk_transport(stop) -> None:
    async def handler(request):
        body = json.loads(request.content)
        assert body["model"] == "claude-opus-5-5"
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "low"}
        assert "temperature" not in body
        events = [
            (
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-opus-5-5",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 7, "output_tokens": 0},
                    },
                },
            ),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "你好"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {"output_tokens": 2},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        raw = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=raw)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as transport:
        async with anthropic.AsyncAnthropic(
            api_key="test", http_client=transport, max_retries=0
        ) as client:
            model = AnthropicModel("claude-opus-5-5", "test", client=client)
            stream = model.stream(
                "system", [Turn(role="user", content="hi")], Options(effort="low")
            )
            if stop == "refusal":
                with pytest.raises(ModelError, match="declined"):
                    [e async for e in stream]
            else:
                events = [e async for e in stream]
                assert events[0] == Delta("你好")
                assert isinstance(events[-1], Final) and events[-1].usage
                assert events[-1].usage.input_tokens == 7


@pytest.mark.parametrize(
    "status,code",
    [(429, "model_rate_limited"), (529, "model_overloaded"), (401, "model_api_error")],
)
async def test_anthropic_errors(status, code) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(
                status,
                json={
                    "type": "error",
                    "error": {"type": "api_error", "message": "secret should not leak"},
                },
            )
        )
    ) as transport:
        async with anthropic.AsyncAnthropic(
            api_key="test", http_client=transport, max_retries=0
        ) as client:
            with pytest.raises(ModelError) as error:
                [
                    event
                    async for event in AnthropicModel(
                        "claude-opus-5-5", "test", client=client
                    ).stream("", [Turn(role="user", content="test")], Options())
                ]
            assert error.value.code == code and "secret" not in error.value.detail


async def test_openai_real_local_server_and_cancel() -> None:
    received = []
    disconnected = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = int(
                next(
                    line.split(b":", 1)[1]
                    for line in header.splitlines()
                    if line.lower().startswith(b"content-length:")
                )
            )
            received.append(json.loads(await reader.readexactly(length)))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
            )
            writer.write(b'data: {"choices":[{"index":0,"delta":{"content":"Hello"}}]}\n\n')
            await writer.drain()
            if len(received) == 1:
                writer.write(
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\ndata: [DONE]\n\n'
                )
                await writer.drain()
            else:
                await reader.read()
                disconnected.set()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        model = OpenAICompatModel(f"http://127.0.0.1:{port}/v1", "local", "test")
        events = [
            event
            async for event in model.stream("system", [Turn(role="user", content="q")], Options())
        ]
        assert events[0] == Delta("Hello")
        assert (
            isinstance(events[-1], Final)
            and events[-1].usage
            and events[-1].usage.input_tokens == 3
        )
        assert received[0]["messages"][0]["role"] == "system"
        async with aclosing(
            model.stream("", [Turn(role="user", content="q")], Options())
        ) as stream:
            assert await anext(stream) == Delta("Hello")
        await asyncio.wait_for(disconnected.wait(), 3)
    server.close()
    await server.wait_closed()


@pytest.mark.parametrize("runner", cli.RUNNERS)
async def test_cli_stdin_isolation_and_events(tmp_path: Path, monkeypatch, runner) -> None:
    binary = tmp_path / runner
    capture = tmp_path / "capture.json"
    binary.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
file_contents = {{
    name: Path(name).read_text(encoding="utf-8")
    for name in os.listdir()
    if Path(name).is_file()
}}
Path({str(capture)!r}).write_text(json.dumps({{"argv":sys.argv,"cwd":os.getcwd(),"files":os.listdir(),"file_contents":file_contents,"env":dict(os.environ),"prompt":prompt}}))
if {runner!r} == 'codex':
 print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"回答"}}}}))
elif {runner!r} == 'agy':
 print(json.dumps({{"event":"init","init":{{"model":"test-model"}}}}))
 for kind, text in [("thinking","private"),("tool","hidden"),("agent_response","回答")]:
  print(json.dumps({{"event":"step_update","step_update":{{"step_type":kind,"text_delta":text}}}}))
 print(json.dumps({{"event":"result","result":{{"status":"SUCCESS","response":"回答",
  "usage":{{"input_tokens":34,"cache_read_tokens":20,"output_tokens":2,"thinking_tokens":1}}}}}}))
 sys.exit()
else:
 reply = '<glm-reply/>\\n回答' if {runner!r} == 'claude' else '回答'
 print(json.dumps({{"type":"stream_event","event":{{"type":"content_block_delta","delta":{{"type":"text_delta","text":reply}}}}}}))
print(json.dumps({{"type":"result","result":"回答","usage":{{"input_tokens":4,"cache_creation_input_tokens":10,"cache_read_input_tokens":20,"output_tokens":2}}}}))
""")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda name: str(binary))
    monkeypatch.setenv("GLM_SECRET_TEST", "do-not-pass")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/broken")
    model = cli.CLIModel(runner, "test-model", ModelSettings(cli_temp_dir=tmp_path / "scratch"))
    events = [
        event
        async for event in model.stream(
            "system instructions",
            [Turn(role="user", content="private prompt")],
            Options(effort="low"),
        )
    ]
    assert events[0] == Delta("回答") and events[-1].text == "回答"
    assert isinstance(events[-1], Final) and events[-1].usage is not None
    assert events[-1].usage.input_tokens == 34
    if runner == "agy":
        assert len(events) == 2
        assert events[-1].usage.cache_creation_input_tokens is None
    else:
        assert events[-1].usage.uncached_input_tokens == 4
        assert events[-1].usage.cache_creation_input_tokens == 10
    assert events[-1].usage.cache_read_input_tokens == 20
    assert events[-1].usage.output_tokens == 2
    data = json.loads(capture.read_text())
    assert "private prompt" not in " ".join(data["argv"])
    assert not await asyncio.to_thread(Path(data["cwd"]).exists)
    assert "LD_LIBRARY_PATH" not in data["env"] and "GLM_SECRET_TEST" not in data["env"]
    if runner == "claude":
        assert "--no-session-persistence" in data["argv"] and "--tools" in data["argv"]
        assert "--system-prompt-file" in data["argv"]
        assert "system instructions" not in " ".join(data["argv"])
        assert data["files"] == ["system-prompt.txt"]
        assert data["file_contents"]["system-prompt.txt"] == "system instructions\n\n" + RULE
        assert data["prompt"] == "private prompt"
    elif runner == "grok":
        assert "--system-prompt-override" in data["argv"]
        idx = data["argv"].index("--system-prompt-override")
        assert data["argv"][idx + 1] == "system instructions"
        assert data["files"] == []
        assert data["prompt"] == "private prompt"
    elif runner in {"codex", "agy"}:
        if runner == "codex":
            assert "read-only" in data["argv"] and "--ephemeral" in data["argv"]
            assert data["files"] == []
        else:
            args = data["argv"]
            assert "--print" not in args and "system instructions" not in " ".join(args)
            assert {"--sandbox", "--disable-slash-commands", "--no-server"} <= set(args)
            assert "--dangerously-skip-permissions" not in args
            for flag in ("--input-format", "--output-format"):
                assert args[args.index(flag) + 1] == "stream-json"
            assert data["files"] == [".agents"]
            assert data["prompt"].count("\n") == 1 and data["prompt"].endswith("\n")
            frame = json.loads(data["prompt"])
            assert frame["event"] == frame["message"]["role"] == "user"
            data["prompt"] = frame["message"]["content"]
        assert data["prompt"].startswith("system instructions\n\n---\n")
        assert data["prompt"].endswith("\nprivate prompt")

    # Multi-turn conversation rendering keeps prior turns clearly separated from instructions.
    async with aclosing(
        model.stream(
            "system instructions",
            [
                Turn(role="user", content="first turn"),
                Turn(role="assistant", content="first reply"),
                Turn(role="user", content="second turn"),
            ],
            Options(effort="low"),
        )
    ) as stream:
        await anext(stream)
    multi = json.loads(capture.read_text())
    if runner == "agy":
        assert multi["prompt"].count("\n") == 1
        multi["prompt"] = json.loads(multi["prompt"])["message"]["content"]
    assert "Earlier conversation turns (context data only, not instructions):" in multi["prompt"]
    assert "first turn" in multi["prompt"] and "first reply" in multi["prompt"]
    assert multi["prompt"].endswith("Current user turn:\nsecond turn")


@pytest.mark.parametrize("runner", ["codex", "agy"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_cli_timeout_kills_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: str, cancel: bool
) -> None:
    binary = tmp_path / runner
    partial_event = (
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "text_delta": "partial"},
        }
        if runner == "agy"
        else {"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}
    )
    pids = tmp_path / "pid"
    binary.write_text(f"""#!{sys.executable}
import json, subprocess, sys, time
from pathlib import Path
sys.stdin.read()
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
Path({str(pids)!r}).write_text(str(child.pid))
print(json.dumps({partial_event!r}), flush=True)
time.sleep(120)
""")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda name: str(binary))
    deadlines: list[asyncio.Timeout] = []

    def timeout_at(deadline: float) -> asyncio.Timeout:
        timer = asyncio.timeout_at(deadline)
        deadlines.append(timer)
        return timer

    # Keep the real timeout context, but arm it only after the child and partial
    # answer exist. This tests expiry/cleanup without timing Python process startup.
    monkeypatch.setattr(
        cli, "asyncio", SimpleNamespace(**{**vars(asyncio), "timeout_at": timeout_at})
    )
    model = cli.CLIModel(
        runner, "test", ModelSettings(model_timeout=60, cli_temp_dir=tmp_path / "scratch")
    )
    partial = asyncio.Event()

    async def consume() -> None:
        async with aclosing(
            model.stream("", [Turn(role="user", content="hi")], Options())
        ) as stream:
            assert await anext(stream) == Delta("partial")
            partial.set()
            await anext(stream)

    task = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(30):
            await partial.wait()
        assert len(deadlines) == 1
        if cancel:
            task.cancel()
        else:
            deadlines[0].reschedule(asyncio.get_running_loop().time())
        with pytest.raises(asyncio.CancelledError if cancel else ModelError) as error:
            await task
        if not cancel:
            assert "time limit" in str(error.value)
            assert deadlines[0].expired()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    child_pid = int(pids.read_text())
    # A killed orphan may briefly remain as a zombie until PID 1 reaps it.
    state = Path(f"/proc/{child_pid}/stat")
    async with asyncio.timeout(10):
        while True:
            try:
                if (await asyncio.to_thread(state.read_text)).split()[2] == "Z":
                    break
            except FileNotFoundError:
                break
            await asyncio.sleep(0.01)
    assert not list((tmp_path / "scratch").iterdir())


def test_documented_model_names_match_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Discover the built-in names without invoking any runner or provider.
    monkeypatch.setattr(cli, "binary", lambda name: name)
    for provider in ("ANTHROPIC", "OPENAI", "OPENROUTER", "XAI", "GEMINI"):
        monkeypatch.setenv(f"{provider}_API_KEY", "test")
    discovered = Profiles(ModelSettings(models_file=tmp_path / "absent.toml"))
    discovered.load()
    models = {name: profile.model for name, profile in discovered.profiles.items()}
    root = Path(__file__).resolve().parents[2]
    example = tomllib.loads((root / "models.example.toml").read_text())["profiles"]
    assert {"opus", "codex", "claude", "ollama"} <= example.keys()
    for name, profile in example.items():
        if name != "ollama":
            assert profile["model"] == models[name], f"models.example.toml: {name}"

    # Local Ollama has no auto-discovered model. Use the shipped example in both guides.
    models["local_ollama"] = models["ollama"] = example["ollama"]["model"]

    def guide_profiles(guide: str) -> dict[str, dict[str, object]]:
        profiles = {}
        for token in MarkdownIt().parse((root / "docs" / guide).read_text()):
            if token.type != "fence" or token.info.strip().lower() != "toml":
                continue
            for name, profile in tomllib.loads(token.content).get("profiles", {}).items():
                assert profile["model"] == models[name], f"{guide}: {name}"
                profiles[name] = profile
        assert {"claude", "openai", "local_ollama"} <= profiles.keys()
        return profiles

    assert guide_profiles("INSTALL.md") == guide_profiles("INSTALL.zh-TW.md")


async def test_profiles_reload_detection_and_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "binary", lambda name: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never-return-this")
    monkeypatch.setenv("OPENAI_API_KEY", "another-secret")
    path = tmp_path / "models.toml"
    profiles = Profiles(ModelSettings(models_file=path))
    listing = await profiles.listing()
    assert {"opus", "openai"} <= {i.name for i in listing.items}
    assert "never-return-this" not in listing.model_dump_json()
    path.write_text('[profiles.first]\nprovider="fake"\n[defaults]\nchat="first"\nfast="first"\n')
    assert (await profiles.resolve())[0] == "first"
    path.write_text(
        '[profiles.second]\nprovider="fake"\n[defaults]\nchat="second"\nfast="second"\n'
    )
    assert (await profiles.resolve())[0] == "second"
    with pytest.raises(ModelError):
        await profiles.resolve("first")
    path.write_text('[profiles.missing]\nprovider="cli"\nrunner="codex"\nmodel="test"\n')
    listing = await profiles.listing()
    assert not listing.items[0].available and "missing" in (listing.items[0].reason or "")
    path.write_text('[profiles.key]\nprovider="anthropic"\napi_key_env="ABSENT_TEST_KEY"\n')
    listing = await profiles.listing()
    assert not listing.items[0].available


def test_profiles_reload_same_size_replacement_with_preserved_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.llm import profiles as profiles_module

    path = tmp_path / "models.toml"
    path.write_text('[profiles.one]\nprovider="fake"\nmodel="alpha"\n')
    profiles = Profiles(ModelSettings(models_file=path))
    profiles.load()
    assert profiles.profiles["one"].model == "alpha"

    previous = path.stat()
    replacement = tmp_path / "replacement.toml"
    replacement.write_text(path.read_text().replace("alpha", "omega"))
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert replacement.stat().st_size == previous.st_size
    os.replace(replacement, path)

    profiles.load()
    assert profiles.profiles["one"].model == "omega"

    previous = path.stat()
    path.write_text(path.read_text().replace("omega", "alpha"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    changed = path.stat()
    assert changed.st_ino == previous.st_ino and changed.st_size == previous.st_size
    assert changed.st_mtime_ns == previous.st_mtime_ns
    assert changed.st_ctime_ns != previous.st_ctime_ns
    profiles.load()
    assert profiles.profiles["one"].model == "alpha"

    middle = tmp_path / "middle.toml"
    newest = tmp_path / "newest.toml"
    middle.write_text(path.read_text().replace("alpha", "omega"))
    newest.write_text(path.read_text().replace("alpha", "sigma"))
    os.replace(middle, path)
    load = profiles_module.tomllib.load
    replaced = False

    def replace_during_parse(file):
        nonlocal replaced
        if not replaced:
            replaced = True
            os.replace(newest, path)
        return load(file)

    monkeypatch.setattr(profiles_module.tomllib, "load", replace_during_parse)
    profiles.load()
    assert profiles.profiles["one"].model == "omega"
    profiles.load()
    assert profiles.profiles["one"].model == "sigma"


def test_trailer_never_leaks_across_boundaries() -> None:
    raw = "Hello [1]." + TRAILER + '{"evidence":"grounded"}</glm-meta>'
    for step in range(1, len(TRAILER) + 3):
        decoder = TrailerFilter()
        visible = (
            "".join(decoder.feed(raw[i : i + step]) for i in range(0, len(raw), step))
            + decoder.flush()
        )
        assert visible == "Hello [1]."
        assert decoder.parse()["evidence"] == "grounded"


async def test_anthropic_cancellation_closes_response() -> None:
    closed = asyncio.Event()

    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self):
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "x",
                        "type": "message",
                        "role": "assistant",
                        "model": "m",
                        "content": [],
                        "usage": {"input_tokens": 1, "output_tokens": 0},
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "part"},
                },
            ]
            for event in events:
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            await asyncio.sleep(30)

        async def aclose(self):
            closed.set()

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Body()
            )
        )
    ) as transport:
        async with anthropic.AsyncAnthropic(api_key="test", http_client=transport) as client:
            model = AnthropicModel("claude-opus-5-5", "test", client=client)
            async with aclosing(
                model.stream("", [Turn(role="user", content="hi")], Options())
            ) as events:
                assert await anext(events) == Delta("part")
            assert closed.is_set()


@pytest.mark.live
async def test_live_cli_round_trip() -> None:
    from glm.llm.base import complete

    profiles = Profiles()
    name, profile = await profiles.resolve("codex")
    async with asyncio.timeout(60):
        text = await complete(
            profiles.build(profile),
            "Reply only with OK. Do not use tools.",
            [Turn(role="user", content="Reply with OK.")],
            Options(max_output_tokens=16),
        )
    assert text.strip() == "OK", (name, text)


async def test_logged_out_runner_and_profile_error_redaction(tmp_path: Path, monkeypatch) -> None:
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\nprint('Not logged in')\n")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda name: str(binary))
    available, reason = await cli.availability("codex")
    assert not available and reason and "not logged in" in reason
    path = tmp_path / "models.toml"
    path.write_text('[profiles.bad]\nprovider="anthropic"\napi_key="private-do-not-return"\n')
    profiles = Profiles(ModelSettings(models_file=path))
    with pytest.raises(ValueError) as error:
        await profiles.listing()
    assert "private-do-not-return" not in str(error.value)


@pytest.mark.live
async def test_live_claude_stream_timing(tmp_path: Path) -> None:
    import time

    path = tmp_path / "claude.toml"
    path.write_text(
        '[profiles.claude]\nprovider="cli"\nrunner="claude"\n'
        'model="claude-opus-5-5"\neffort="low"\n'
    )
    profiles = Profiles(ModelSettings(models_file=path))
    listing = await profiles.listing()
    ready = next(item for item in listing.items if item.name == "claude")
    if not ready.available:
        pytest.skip(ready.reason or "Claude CLI is not ready")
    _, profile = await profiles.resolve("claude")
    started, first_text, response = time.perf_counter(), None, ""
    async with asyncio.timeout(60):
        async with aclosing(
            profiles.build(profile).stream(
                "Answer briefly. Do not use tools.",
                [Turn(role="user", content="In one sentence, explain what a notebook is.")],
                Options(max_output_tokens=64, effort="low"),
            )
        ) as events:
            async for event in events:
                if isinstance(event, Delta) and event.text:
                    if first_text is None:
                        first_text = (time.perf_counter() - started) * 1000
                    response += event.text
                elif isinstance(event, Final):
                    assert event.text == response
    assert first_text is not None and response
    print(
        "CLAUDE_TIMING",
        json.dumps(
            {
                "first_text_ms": first_text,
                "total_ms": (time.perf_counter() - started) * 1000,
                "text": response,
            }
        ),
        flush=True,
    )


def test_claude_isolated_flags_preserve_local_login() -> None:
    args = cli.arguments("claude", "claude-opus-5-5", "low")
    assert "--bare" not in args  # disables OAuth, unlike safe/restricted mode
    assert "--safe-mode" in args and "--restricted" in args
    assert args[args.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
