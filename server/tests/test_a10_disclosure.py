"""Private database errors must stay in logs rather than API responses or restore marks."""
# ruff: noqa: F811

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import httpx
import oracledb
import pytest
from answer_data import seed
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.api.routers import archive as archive_router
from glm.api.routers import cloud, joplin_dav, openai_compat, pages
from glm.archive import runs
from glm.archive.errors import ArchiveDamaged, RestoreFailed
from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.cloud.models import CloudError
from glm.cloud.service import CloudService
from glm.db.sql import transaction
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.pages.renderer import Renderer, RendererUnavailable
from glm.pages.service import PageAnswers
from glm.pages.settings import PageSettings
from glm.store import archive as archive_store
from glm.store import chat

MARKER = "PRIVATE_SYNTHETIC_ORACLE_DRIVER_TEXT"


async def oracle_failure(db: Sandbox) -> oracledb.Error:
    async with db.connection() as conn:
        try:
            with conn.cursor() as cursor:
                await cursor.execute(
                    "begin raise_application_error(-20042, :detail); end;", {"detail": MARKER}
                )
        except oracledb.Error as exc:
            return exc
    raise AssertionError("Oracle did not raise the injected error")


@pytest.mark.parametrize("wrapped", [False, True])
async def test_restore_status_and_events_hide_database_error(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wrapped: bool,
) -> None:
    original = await oracle_failure(db)

    async def fail(*args: object, **kwargs: object) -> None:
        if wrapped:
            raise RestoreFailed(f"wrapped failure: {original}") from original
        raise original

    monkeypatch.setattr(runs, "restore_file", fail)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    manager = runs.RestoreRuns()
    app.state.archive_restores = manager
    path = tmp_path / "upload"
    path.write_bytes(b"archive")
    caplog.set_level(logging.WARNING)
    run = manager.start(
        db.registry,
        db.slug,
        path,
        passphrase=None,
        archive={},
        summary={},
        actor="owner",
        settings=FAST,
    )
    assert run.task is not None
    await run.task
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        status = await client.get("/api/v1/notebooks/test/archive/restore")
        events = await client.get("/api/v1/notebooks/test/archive/restore/events")
    assert status.status_code == events.status_code == 200
    assert MARKER not in status.text
    assert MARKER not in events.text
    assert MARKER in caplog.text


async def test_restore_mark_hides_database_error(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = await oracle_failure(db)
    path = tmp_path / "restore.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)

    def fail(table: str, done: int) -> None:
        raise original

    caplog.set_level(logging.WARNING)
    with pytest.raises(RestoreFailed) as caught:
        await restore_file(db.registry, "target", path, settings=FAST, after_table=fail)
    async with target.connection() as conn:
        mark = await archive_store.restore_mark(conn)
    assert mark is not None
    assert MARKER not in str(mark["error"])
    assert MARKER not in str(caught.value)
    assert MARKER in caplog.text


async def test_database_listing_error_is_safe(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = await oracle_failure(db)
    caplog.set_level(logging.WARNING)

    async def fail(*args: object, **kwargs: object) -> None:
        raise original

    monkeypatch.setattr(db.registry, "_list_entry", fail)
    info = (await db.registry.list())[0]
    assert info.error is not None and "ORA-20042" in info.error
    assert MARKER not in info.error
    assert MARKER in caplog.text


async def test_openai_database_error_is_safe(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = await oracle_failure(db)
    caplog.set_level(logging.WARNING)

    async def fail(*args: object, **kwargs: object) -> None:
        raise original

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    monkeypatch.setattr(
        openai_compat,
        "service",
        lambda request: SimpleNamespace(profiles=SimpleNamespace(listing=fail)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/models")
    assert response.status_code == 503
    assert "ORA-20042" in response.text and type(original).__name__ in response.text
    assert MARKER not in response.text
    assert MARKER in caplog.text


async def test_openai_validation_and_missing_job_do_not_echo_exceptions(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        missing_id = "00000000000000000000000000"
        missing = await client.get(f"/api/v1/notebooks/test/jobs/{missing_id}")
        invalid = await client.post(
            "/v1/chat/completions", json={"model": "x" * 300, "messages": []}
        )
    assert missing.status_code == 404 and missing_id not in missing.text
    assert invalid.status_code == 400 and "input_value" not in invalid.text


def test_old_restore_mark_error_is_not_returned() -> None:
    status = runs.status_from_mark({"restore_id": "old", "state": "failed", "error": MARKER}, FAST)
    assert MARKER not in str(status)


async def test_owner_route_sweep_hides_oracle_text(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = await oracle_failure(db)
    await db.registry.close()

    async def fail(conn: object) -> None:
        raise original

    monkeypatch.setattr(db.registry, "_session_init", fail)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    routes = [
        "/api/v1/notebooks",
        "/api/v1/notebooks/test",
        "/api/v1/notebooks/test/stats",
        "/api/v1/notebooks/test/sources",
        "/api/v1/notebooks/test/jobs",
        "/api/v1/notebooks/test/threads",
        "/api/v1/notebooks/test/artifacts",
        "/api/v1/notebooks/test/tokens",
        "/api/v1/notebooks/test/archive",
        "/api/v1/notebooks/test/archive/restore",
        "/api/v1/notebooks/test/archive/restore/events",
        "/api/v1/agent-tokens",
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        for path in routes:
            response = await client.get(path)
            assert MARKER not in response.text, path


@pytest.mark.parametrize("surface", ["dav", "cloud", "cloud_timeout", "page", "thread"])
async def test_caught_route_errors_do_not_echo_exception_text(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    surface: str,
) -> None:
    errors = {
        "dav": ValueError(MARKER),
        "cloud": CloudError(MARKER),
        "cloud_timeout": TimeoutError(MARKER),
        "page": RendererUnavailable(MARKER),
        "thread": chat.ThreadBusyError(MARKER),
    }

    async def fail(*args: object, **kwargs: object) -> None:
        raise errors[surface]

    if surface == "dav":
        monkeypatch.setattr(joplin_dav, "handle", fail)
        method, path, payload = "GET", "/dav/test/item", None
    elif surface in {"cloud", "cloud_timeout"}:
        monkeypatch.setattr(
            cloud, "service", lambda request: SimpleNamespace(profiles=fail, change_state=fail)
        )
        method, path, payload = (
            ("GET", "/api/v1/cloud/profiles", None)
            if surface == "cloud"
            else ("POST", "/api/v1/notebooks/test/cloud/start", None)
        )
    elif surface == "page":
        monkeypatch.setattr(pages, "renderer", lambda request: SimpleNamespace(render=fail))
        method, path, payload = "POST", "/api/v1/notebooks/test/pages/render", {"draft": "test"}
    else:
        monkeypatch.setattr(chat, "delete_thread", fail)
        method, path, payload = (
            "DELETE",
            "/api/v1/notebooks/test/threads/00000000000000000000000000",
            None,
        )
    db.registry.settings.auth_disabled = True
    caplog.set_level(logging.WARNING)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.request(method, path, json=payload)
    assert response.status_code in {409, 422, 503, 504}
    assert MARKER not in response.text
    assert MARKER in caplog.text


async def test_cloud_profile_failure_uses_a_stable_description(
    db: Sandbox,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(*args: object, **kwargs: object) -> NoReturn:
        raise CloudError(MARKER)

    caplog.set_level(logging.WARNING)
    result = await CloudService(db.registry, factory=fail).profiles("test")
    assert MARKER not in str(result[0].error)
    assert MARKER in caplog.text


async def test_page_status_and_answer_warnings_hide_renderer_stderr_and_exception(
    db: Sandbox,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await seed(db.registry, db.slug, [("Trees", "Trees reduce heat.")])
    models_path = tmp_path / "models.toml"
    models_path.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    base = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    async with db.connection() as conn, transaction(conn):
        tid = (await chat.create_thread(conn)).id

    fake_node = tmp_path / "node"
    fake_node.write_text(f"#!/bin/sh\necho {MARKER} >&2\nexit 1\n")
    fake_node.chmod(0o755)
    bad_renderer = Renderer(PageSettings(page_node=str(fake_node)))

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    app.state.page_renderer = bad_renderer
    app.state.answers = base
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        status_resp = await client.get("/api/v1/notebooks/test/pages/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["available"] is False

    node_service = PageAnswers(base, bad_renderer)
    node_result = await node_service.answer(
        await node_service.prepare(
            db.slug, tid, MessageRequest(content="Trees heat", format="page")
        )
    )

    async def ready_check() -> None:
        return None

    render_node = tmp_path / "node-render"
    render_node.write_text(
        f'#!/bin/sh\nif [ "$1" = "-e" ]; then exit 0; fi\necho {MARKER} >&2\nexit 1\n'
    )
    render_node.chmod(0o755)
    render_only = Renderer(PageSettings(page_node=str(render_node)))
    node_render_service = PageAnswers(
        base,
        SimpleNamespace(check=ready_check, render=render_only.render),  # type: ignore[arg-type]
    )
    node_render_result = await node_render_service.answer(
        await node_render_service.prepare(
            db.slug, tid, MessageRequest(content="Trees heat", format="page")
        )
    )

    async def fail_render(*args: object, **kwargs: object) -> NoReturn:
        raise RendererUnavailable(MARKER)

    stub_renderer = SimpleNamespace(check=ready_check, render=fail_render)
    stub_service = PageAnswers(base, stub_renderer)  # type: ignore[arg-type]
    stub_result = await stub_service.answer(
        await stub_service.prepare(
            db.slug, tid, MessageRequest(content="Trees heat", format="page")
        )
    )

    assert MARKER not in str(status_body["reason"])
    assert status_body["reason"] == "The isolated page renderer failed to start."
    assert MARKER not in str(node_result.assistant_message.warnings)
    assert MARKER not in str(node_result.assistant_message.warning_details)
    assert MARKER not in str(node_render_result.assistant_message.warnings)
    assert MARKER not in str(node_render_result.assistant_message.warning_details)
    assert MARKER not in str(stub_result.assistant_message.warnings)
    assert MARKER not in str(stub_result.assistant_message.warning_details)
    assert (
        "Page rendering is unavailable / 頁面轉譯無法使用" in stub_result.assistant_message.warnings
    )
    assert MARKER in caplog.text


async def test_archive_problem_hides_implicit_context_exception(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_verify(*args: object, **kwargs: object) -> NoReturn:
        try:
            raise ValueError(MARKER)
        except ValueError as exc:
            raise ArchiveDamaged(f"corrupt archive: {exc}")  # noqa: B904

    monkeypatch.setattr(archive_router, "verify_file", fail_verify)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/notebooks/test/archive/restore",
            headers={"X-GLM-Request": "1"},
            content=b"archive",
        )
    assert response.status_code == 422
    assert MARKER not in response.text
    assert response.json()["detail"] == (
        "The archive operation failed; check the server log. / 封存作業失敗，請查看伺服器日誌。"
    )
    assert MARKER in caplog.text


async def test_page_renderer_timeouts_and_invalid_outputs_log_stderr_once_and_hide_marker(
    db: Sandbox,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await seed(db.registry, db.slug, [("Trees", "Trees reduce heat.")])
    models_path = tmp_path / "models.toml"
    models_path.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    base = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    async with db.connection() as conn, transaction(conn):
        tid = (await chat.create_thread(conn)).id

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    app.state.answers = base
    caplog.set_level(logging.WARNING)

    def make_node(name: str, body: str) -> Renderer:
        script = tmp_path / name
        script.write_text(f"#!{sys.executable}\nimport sys, time\n{body}\n")
        script.chmod(0o755)
        return Renderer(PageSettings(page_node=str(script), page_timeout=0.2))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for name, marker, expected_reason, expected_status, body in [
            (
                "node-version-timeout",
                f"{MARKER}_VERSION_TIMEOUT",
                "Node.js 24 or later is required for page rendering.",
                "ended at the time limit",
                (
                    f"sys.stderr.write({f'{MARKER}_VERSION_TIMEOUT\\n'!r})\n"
                    "sys.stderr.flush()\n"
                    "time.sleep(5)"
                ),
            ),
            (
                "node-probe-timeout",
                f"{MARKER}_PROBE_TIMEOUT",
                "The isolated page renderer timed out during startup check.",
                "ended at the time limit",
                (
                    'if "-e" in sys.argv:\n'
                    "    sys.exit(0)\n"
                    f"sys.stderr.write({f'{MARKER}_PROBE_TIMEOUT\\n'!r})\n"
                    "sys.stderr.flush()\n"
                    "time.sleep(5)"
                ),
            ),
            (
                "node-not-json",
                f"{MARKER}_NOT_JSON",
                "The isolated page renderer returned invalid JSON.",
                "code 0",
                (
                    'if "-e" in sys.argv:\n'
                    "    sys.exit(0)\n"
                    f"sys.stderr.write({f'{MARKER}_NOT_JSON\\n'!r})\n"
                    'sys.stdout.write("not-json")\n'
                    "sys.exit(0)"
                ),
            ),
            (
                "node-invalid-page",
                f"{MARKER}_INVALID_PAGE",
                "The isolated page renderer did not return a valid page.",
                "code 0",
                (
                    'if "-e" in sys.argv:\n'
                    "    sys.exit(0)\n"
                    f"sys.stderr.write({f'{MARKER}_INVALID_PAGE\\n'!r})\n"
                    "sys.stdout.write('{\"ok\": false}')\n"
                    "sys.exit(0)"
                ),
            ),
        ]:
            caplog.clear()
            current_renderer = make_node(name, body)
            app.state.page_renderer = current_renderer
            status_resp = await client.get("/api/v1/notebooks/test/pages/status")
            assert status_resp.status_code == 200
            status_body = status_resp.json()
            assert status_body["available"] is False
            assert status_body["reason"] == expected_reason
            assert marker not in status_resp.text

            service = PageAnswers(base, current_renderer)
            answer = await service.answer(
                await service.prepare(
                    db.slug, tid, MessageRequest(content="Trees heat", format="page")
                )
            )
            assert marker not in str(answer.assistant_message.model_dump())
            lines = [r.getMessage() for r in caplog.records if marker in r.getMessage()]
            assert len(lines) == 1
            assert expected_status in lines[0]

        render_timeout_marker = f"{MARKER}_RENDER_TIMEOUT"
        caplog.clear()
        app.state.page_renderer = make_node(
            "node-render-timeout",
            (
                'if "-e" in sys.argv:\n'
                "    sys.exit(0)\n"
                "payload = sys.stdin.read()\n"
                'if "## Check" in payload:\n'
                "    sys.stdout.write('{\"ok\": true}')\n"
                "    sys.exit(0)\n"
                f"sys.stderr.write({f'{render_timeout_marker}\\n'!r})\n"
                "sys.stderr.flush()\n"
                "time.sleep(5)"
            ),
        )
        status_resp = await client.get("/api/v1/notebooks/test/pages/status")
        assert status_resp.json()["available"] is True
        render_resp = await client.post(
            "/api/v1/notebooks/test/pages/render",
            headers={"X-GLM-Request": "1"},
            json={"draft": "# Title\nBody"},
        )
        assert render_resp.status_code == 200
        assert render_resp.json() == {
            "ok": False,
            "errors": [
                {
                    "line": 1,
                    "component": "limit",
                    "message": "Rendering exceeded its time limit",
                    "example": "Use fewer, smaller diagrams and formulas.",
                }
            ],
        }
        assert render_timeout_marker not in render_resp.text
        lines = [r.getMessage() for r in caplog.records if render_timeout_marker in r.getMessage()]
        assert len(lines) == 1
        assert "ended at the time limit" in lines[0]

        for name, marker, out_text in [
            ("node-render-not-json", f"{MARKER}_RENDER_NOT_JSON", "not-json"),
            ("node-render-invalid-page", f"{MARKER}_RENDER_INVALID_PAGE", '{"ok": false}'),
        ]:
            caplog.clear()
            current_renderer = make_node(
                name,
                (
                    'if "-e" in sys.argv:\n'
                    "    sys.exit(0)\n"
                    "payload = sys.stdin.read()\n"
                    'if "## Check" in payload:\n'
                    "    sys.stdout.write('{\"ok\": true}')\n"
                    "    sys.exit(0)\n"
                    f"sys.stderr.write({f'{marker}\\n'!r})\n"
                    f"sys.stdout.write({out_text!r})\n"
                    "sys.exit(0)"
                ),
            )
            service = PageAnswers(base, current_renderer)
            answer = await service.answer(
                await service.prepare(
                    db.slug, tid, MessageRequest(content="Trees heat", format="page")
                )
            )
            assert (
                "Page rendering is unavailable / 頁面轉譯無法使用"
                in answer.assistant_message.warnings
            )
            assert marker not in str(answer.assistant_message.model_dump())
            lines = [r.getMessage() for r in caplog.records if marker in r.getMessage()]
            assert len(lines) == 1
            assert "code 0" in lines[0]
