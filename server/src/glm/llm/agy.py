"""Antigravity headless stream-json protocol."""

import json
from pathlib import Path
from typing import Any

from glm.llm.base import ModelError, Usage

AGENT = "glm-answer-only"
# The CLI resolves --agent by name in the workspace. Only static configuration
# goes here. No notebook content or operator instructions belong on disk.
_CONFIG = f"""---
name: {AGENT}
description: Respond only to the supplied text
mainAgent: true
subagent: false
excludeDefaultComponents: true
inheritMcp: false
inheritCustomizations: false
tools: []
skills: []
agents: []
rules: []
plugins: []
hooks: []
---
# Task
Respond only to the supplied text. Do not use tools.
"""


def prepare(scratch: Path, prompt: str) -> str:
    agents = scratch / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / f"{AGENT}.md").write_text(_CONFIG, encoding="utf-8")
    frame = {"event": "user", "message": {"role": "user", "content": prompt}}
    return json.dumps(frame, ensure_ascii=False) + "\n"


def signed_in(status: Any) -> bool:
    if not isinstance(status, dict) or status.get("status") != "SUCCESS":
        return False
    command = status.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return False
    quota = command.get("data")
    return (
        isinstance(quota, dict) and isinstance(quota.get("groups"), list) and bool(quota["groups"])
    )


def invalid() -> ModelError:
    return ModelError("cli_protocol_error", "CLI returned invalid streaming JSON.")


def decode(data: dict[str, Any]) -> tuple[str, Usage | None]:
    event = data.get("event")
    if event == "step_update":
        step = data.get("step_update")
        if not isinstance(step, dict):
            raise invalid()
        if step.get("step_type") == "agent_response":
            delta = step.get("text_delta", "")
            if not isinstance(delta, str):
                raise invalid()
            return delta, None
    if event == "error":
        raise ModelError("cli_error", "agy failed; check its login and model configuration.")
    if event != "result":
        return "", None
    result = data.get("result")
    if not isinstance(result, dict):
        raise invalid()
    if result.get("status") != "SUCCESS":
        raise ModelError("cli_error", "agy failed; check its login and model configuration.")
    if not isinstance(result.get("response", ""), str):
        raise invalid()
    usage = result.get("usage")
    if usage is None:
        return "", None
    if not isinstance(usage, dict):
        raise invalid()
    for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
        count = usage.get(key)
        if count is not None and (type(count) is not int or count < 0):
            raise invalid()
    # The terminal usage already totals the turn, including thinking in output.
    return "", Usage(
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        cache_read_input_tokens=usage.get("cache_read_tokens"),
    )
