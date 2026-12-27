"""Exercise the same failures through the HTTP routes and a connected MCP client."""

import json
from typing import Never

import httpx
import oracledb
import pytest
from answer_data import seed
from conftest import Sandbox
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session
from test_answers import thread
from test_api_exposure import OWNER, client_for

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.db.sql import SESSION_LIMIT_MESSAGE
from glm.llm.base import ModelError
from glm.llm.settings import ModelSettings
from glm.mcp.auth import LOCAL
from glm.mcp.server import create_server
from glm.mcp.tools import Tools

ROOT = "/api/v1/notebooks/test"
MARKER = "synthetic_private_diagnostic"
GENERIC = "The answer could not be completed; retry the request."


@pytest.fixture
def tools(db: Sandbox) -> Tools:
    ModelSettings().models_file.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    return Tools(Answers(db.registry), {"test": LOCAL})


def check_error(result: types.CallToolResult, code: str, detail: str) -> None:
    assert result.isError
    assert result.structuredContent == {"error": code, "detail": detail}
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    assert code in content.text and detail in content.text
    assert MARKER not in result.model_dump_json()


async def test_session_limit(db: Sandbox, tools: Tools, monkeypatch: pytest.MonkeyPatch) -> None:
    async def busy(*args: object) -> Never:
        raise DatabaseSessionLimit()

    monkeypatch.setattr(Answers, "search", busy)
    body = {"query": "test"}
    async with client_for(db) as client:
        response = await client.post("/api/v1/search", json=body, headers=OWNER)
    assert response.status_code == 503 and response.headers["retry-after"] == "30"
    problem = response.json()
    assert problem["code"] == "database_unreachable" and problem["detail"] == SESSION_LIMIT_MESSAGE
    async with create_connected_server_and_client_session(create_server(tools)) as session:
        result = await session.call_tool("search_notebooks", body)
    check_error(result, problem["code"], problem["detail"])


async def test_upload_limit(db: Sandbox, tools: Tools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "0.00001")
    body = {"title": "test", "text": "This exceeds ten bytes."}
    async with client_for(db) as client:
        response = await client.post(
            f"{ROOT}/sources", json={"kind": "text", **body}, headers=OWNER
        )
    assert response.status_code == 413
    problem = response.json()
    assert (
        problem["code"] == "upload_too_large"
        and problem["detail"] == "Source exceeds GLM_MAX_UPLOAD_MB"
    )
    server = create_server(tools, notebook=db.slug)
    async with create_connected_server_and_client_session(server) as session:
        for name, data in (
            ("add_source", body),
            ("add_note", {"title": "test", "body": body["text"]}),
        ):
            check_error(await session.call_tool(name, data), problem["code"], problem["detail"])


@pytest.mark.parametrize("code", ["context_too_large", "model_unavailable"])
async def test_ask_limits(db: Sandbox, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    ModelSettings().models_file.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    body = {"question": "test"}
    if code == "context_too_large":
        await seed(db.registry, db.slug, [("Long", "Evidence for the notebook. " * 200)])
        monkeypatch.setenv("GLM_ANSWER_FULL_MAX_TOKENS", "128")
        body["context_mode"] = "full"
        detail = "Selected sources exceed the full-context limit; use retrieval mode."
    else:
        body["model"] = "absent"
        detail = "No configured model profile is available."
    async with client_for(db) as client:
        response = await client.post(f"{ROOT}/ask", json=body, headers=OWNER)
    problem = response.json()
    assert problem["code"] == code and problem["detail"] == detail
    server = create_server(Tools(Answers(db.registry), {"test": LOCAL}), notebook=db.slug)
    async with create_connected_server_and_client_session(server) as session:
        check_error(await session.call_tool("ask", body), problem["code"], problem["detail"])


@pytest.mark.parametrize(
    "code,detail",
    [
        ("model_rate_limited", "Model rate limit reached; try again later."),
        ("model_connection_error", "Could not connect to the model service."),
        ("model_stream_error", "Model service interrupted the stream."),
        ("model_incomplete", "The model stream ended before completion."),
        ("model_refusal", "The model declined this request."),
        ("model_api_error", "Model service returned HTTP 503."),
        ("model_overloaded", "Model service returned HTTP 529; try again later."),
        ("cli_error", "codex exited with status 1."),
        ("cli_malformed", "claude did not produce a usable reply; ask again."),
        ("cli_protocol_error", "CLI returned invalid streaming JSON."),
        ("cli_empty", "agy returned no answer."),
        ("model_timeout", "CLI generation exceeded its time limit."),
        ("model_output_limit", "CLI output exceeded the size limit."),
        ("model_api_error", "Model service returned HTTP 503. " + MARKER),
        (MARKER, MARKER),
    ],
)
async def test_model_error_event(
    db: Sandbox,
    tools: Tools,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    detail: str,
) -> None:
    async def fail(*args: object) -> Never:
        raise ModelError(code, detail)

    monkeypatch.setattr(Answers, "context", fail)
    path = f"{ROOT}/threads/{await thread(db)}/messages"
    async with client_for(db) as client:
        response = await client.post(path, json={"content": "test"}, headers=OWNER)
        saved = await client.get(path, headers=OWNER)
    assert response.status_code == 200 and saved.status_code == 200
    event = json.loads(response.text.split("event: error\ndata: ")[1].splitlines()[0])
    assert MARKER not in response.text + saved.text
    assert event["code"] == ("answer_failed" if code == MARKER else code)
    assert event["detail"] == (GENERIC if MARKER in detail else detail)
    assert event["message"]["error"] == {"code": event["code"], "detail": event["detail"]}
    if MARKER in detail:
        assert MARKER in caplog.text
    server = create_server(tools, notebook=db.slug)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("ask", {"question": "test"})
    check_error(result, event["code"], event["detail"])


@pytest.mark.parametrize("kind", ["model", "database", "unreachable", "unexpected"])
async def test_private_failure_before_answer(
    db: Sandbox,
    tools: Tools,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    async def fail(*args: object, **kwargs: object) -> Never:
        if kind == "model":
            raise ModelError("model_unavailable", MARKER)
        if kind == "database":
            raise oracledb.DatabaseError("ORA-12541: " + MARKER)
        if kind == "unreachable":
            raise APIError(503, "notebook_unreachable", MARKER)
        raise RuntimeError(MARKER)

    monkeypatch.setattr(Answers, "prepare_exchange", fail)
    body = {"question": "test"}
    server = create_server(tools, notebook=db.slug)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("ask", body)
    assert MARKER in caplog.text and MARKER not in result.model_dump_json()
    caplog.clear()
    db.registry.settings.auth_disabled = True
    transport = httpx.ASGITransport(
        app=create_app(registry=db.registry), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"{ROOT}/ask", json=body, headers=OWNER)
    assert MARKER not in response.text and MARKER in caplog.text
    problem = response.json()
    if kind == "unexpected":
        assert response.status_code == 500 and problem["code"] == "internal_error"
        check_error(result, "operation_failed", problem["detail"])
        return
    assert response.status_code == 503
    assert (
        problem["code"]
        == {
            "model": "model_unavailable",
            "database": "database_error",
            "unreachable": "notebook_unreachable",
        }[kind]
    )
    check_error(result, problem["code"], problem["detail"])
