"""Antigravity's stdin and stream-json contracts, without a real subscription."""

import json
import sys
from pathlib import Path

import pytest

from glm.llm import cli
from glm.llm.base import Delta, Final, ModelError, Options, Turn, Usage
from glm.llm.settings import ModelSettings


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> cli.CLIModel:
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\nimport sys, json, pathlib\n" + script)
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda name: str(binary))
    monkeypatch.delenv("AGY_LLM_GATEWAY_API_KEY", raising=False)
    return cli.CLIModel("agy", "test", ModelSettings(cli_temp_dir=tmp_path / "scratch"))


@pytest.mark.parametrize(
    ("response", "exit_code", "ready"),
    [
        ({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{}]}}}, 0, True),
        ({"status": "FAILED", "response": "private"}, 0, False),
        ({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{}]}}}, 1, False),
        ({"status": "SUCCESS", "response": "private"}, 0, False),
        ({"status": "SUCCESS", "command": None}, 0, False),
        ("private", 0, False),
    ],
)
async def test_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: object, exit_code: int, ready: bool
) -> None:
    raw = response if isinstance(response, str) else json.dumps(response)
    install(
        tmp_path,
        monkeypatch,
        f"""
assert sys.argv[1:] == ['usage', '--json'] and sys.stdin.read() == ''
assert not list(pathlib.Path.cwd().iterdir())
print('private', file=sys.stderr)
print({raw!r})
sys.exit({exit_code})
""",
    )
    ok, reason = await cli.availability("agy")
    assert ok is ready
    assert (reason is None) is ready and "private" not in str(reason)
    monkeypatch.setenv("AGY_LLM_GATEWAY_API_KEY", "test-only")
    assert await cli.availability("agy") == (True, None)


@pytest.mark.parametrize("streamed", [True, False])
async def test_agy_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streamed: bool) -> None:
    model = install(
        tmp_path,
        monkeypatch,
        f"""
args = sys.argv
agent = args[args.index('--agent') + 1]
config = pathlib.Path('.agents/agents', agent + '.md').read_text()
assert 'inheritCustomizations: false' in config and 'excludeDefaultComponents: true' in config
assert 'tools: []' in config and 'private' not in config
prompt = sys.stdin.readlines()
assert len(prompt) == 1 and json.loads(prompt[0])['message']['content'] == 'private\\n"嗨"'
if {streamed}:
 for part in ['一', '二']:
  print(json.dumps(dict(event='step_update',step_update=dict(step_type='agent_response',
   text_delta=part))))
print(json.dumps(dict(event='result',result=dict(status='SUCCESS', response='一二',
 usage=dict(input_tokens=417,output_tokens=48,thinking_tokens=46,cache_read_tokens=0)))))
""",
    )
    request = [Turn(role="user", content='private\n"嗨"')]
    events = [e async for e in model.stream("", request, Options())]
    assert events[:-1] == ([Delta("一"), Delta("二")] if streamed else [Delta("一二")])
    assert events[-1] == Final(
        "一二", "end_turn", Usage(input_tokens=417, output_tokens=48, cache_read_input_tokens=0)
    )


@pytest.mark.parametrize(
    ("event", "code"),
    [
        ({"event": "result", "result": {"status": "FAILED", "response": "private"}}, "cli_error"),
        ({"event": "result", "result": {"status": "CANCELLED"}}, "cli_error"),
        ({"event": "error", "error": "private"}, "cli_error"),
        ({"event": "result", "result": None}, "cli_protocol_error"),
        ({"event": "step_update", "step_update": "private"}, "cli_protocol_error"),
        (
            {"event": "result", "result": {"status": "SUCCESS", "response": []}},
            "cli_protocol_error",
        ),
        (
            {
                "event": "result",
                "result": {"status": "SUCCESS", "usage": {"output_tokens": "private"}},
            },
            "cli_protocol_error",
        ),
        ({"event": "init"}, "model_incomplete"),
        ([], "cli_protocol_error"),
    ],
)
async def test_agy_rejects_failed_or_incomplete_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: object, code: str
) -> None:
    model = install(
        tmp_path,
        monkeypatch,
        f"""
sys.stdin.read()
print("private", file=sys.stderr)
print(json.dumps(dict(event='step_update',step_update=dict(step_type='agent_response',
 text_delta='partial'))))
print({json.dumps(event)!r})
""",
    )
    with pytest.raises(ModelError) as caught:
        [e async for e in model.stream("", [], Options())]
    assert caught.value.code == code and "private" not in str(caught.value)


async def test_agy_caps_result_only_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = install(
        tmp_path,
        monkeypatch,
        """
sys.stdin.read()
print(json.dumps(dict(event='result',result=dict(status='SUCCESS',response='x'*2_000_001))))
""",
    )
    with pytest.raises(ModelError) as caught:
        [e async for e in model.stream("", [], Options())]
    assert caught.value.code == "model_output_limit"
