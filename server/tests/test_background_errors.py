"""A10: dependency diagnostics belong in logs, including after streaming has started."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Never

import oracledb
import pytest
from answer_data import seed
from conftest import Sandbox, present
from learn_support import run
from mcp.shared.memory import create_connected_server_and_client_session
from test_api_exposure import OWNER, client_for
from test_channels import channel_env as channel_env
from test_channels import paired

from glm.answer.service import Answers
from glm.api.errors import APIError
from glm.db.registry import DatabaseRegistry
from glm.db.sql import execute, one, public_database_error, transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.jobs.worker import Worker
from glm.learn import model, service
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.llm.base import ModelError
from glm.llm.settings import ModelSettings
from glm.mcp.auth import LOCAL
from glm.mcp.server import create_server
from glm.mcp.tools import Tools
from glm.store import ingestion, jobs, learn, sources

MARKER = "synthetic_background_marker"
DSN = f"oracle://example:{MARKER}@invalid.example/service"
ROOT = "/api/v1/notebooks/test"


async def test_worker_failure_stored_and_served_safely(
    db: Sandbox, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: object) -> Never:
        raise oracledb.DatabaseError(f"ORA-12541: {DSN}")

    async with db.connection() as conn, transaction(conn):
        job = await jobs.enqueue(conn, "failing.test", {}, max_attempts=1)
    worker = Worker(db.registry)
    worker.handlers = {**worker.handlers, job.kind: fail}
    db.registry.settings.lease_seconds = 60
    await worker.tick()
    await worker.drain()
    async with db.connection() as conn:
        stored = present(await jobs.get(conn, job.id))
    assert stored.state == "failed"
    async with client_for(db) as client:
        response = await client.get(f"{ROOT}/jobs/{job.id}", headers=OWNER)
    assert response.status_code == 200
    assert MARKER not in stored.model_dump_json() + response.text
    assert "DatabaseError" in response.text and "ORA-12541" in response.text
    assert MARKER in caplog.text


async def test_ingest_dependency_failure_is_safe_before_retry(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: object, **kwargs: object) -> Never:
        raise RuntimeError(DSN)

    monkeypatch.setattr("glm.jobs.handlers.ingest.sniff", fail)
    async with db.connection() as conn, transaction(conn):
        created = await ingest.create(conn, SourceCreate(kind="text"), b"test")
    db.registry.settings.lease_seconds = 60
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    async with db.connection() as conn:
        job = present(await jobs.get(conn, created["job"].id))
    async with client_for(db) as client:
        response = await client.get(f"{ROOT}/sources/{created['source']['id']}", headers=OWNER)
    assert response.status_code == 200 and job.state == "queued"
    assert MARKER not in job.model_dump_json() + response.text
    assert "RuntimeError" in (job.last_error or "")
    assert "RuntimeError" in response.json()["status_detail"]
    assert MARKER in caplog.text


async def test_watch_failure_in_checkpoint_and_report(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: object) -> Never:
        raise RuntimeError(DSN)

    monkeypatch.setattr(service, "run_watch", fail)
    report = await run(
        db, Policy(gaps=False, guides=False, overview=False, quality=False, digest=False)
    )
    async with db.connection() as conn:
        checkpoint = present(await learn.checkpoint(conn, report["id"], "watch:builtin:sources"))
    async with client_for(db) as client:
        response = await client.get(f"{ROOT}/learn/runs", headers=OWNER)
    assert response.status_code == 200 and report["report"]["errors"]
    assert MARKER not in str(checkpoint) + str(report) + response.text
    assert "RuntimeError" in checkpoint["error"] and "RuntimeError" in response.text
    assert MARKER in caplog.text


async def test_repeatable_model_failure_checkpoints(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: object) -> Never:
        raise ModelError("model_refusal", DSN)

    ModelSettings().models_file.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nfast="fake"\n'
    )
    monkeypatch.setattr(model, "complete", fail)
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "learn.test", {})
        job = present(await jobs.claim(conn, "test", 300, kinds=["learn.test"]))
    runtime = Runtime(JobContext(db.registry, db.slug, job), Policy())
    with pytest.raises(model.ModelItemError):
        await model.generate(runtime, "probe", "guide", {})
    async with db.connection() as conn:
        item = present(await learn.checkpoint(conn, runtime.owner, "model:probe"))
        failure = present(await learn.checkpoint(conn, "model_failures", "probe"))
    assert item == failure and item["failed"]
    assert MARKER not in str(item)
    assert "ModelError" in item["error"] and MARKER in caplog.text


@pytest.mark.parametrize("kind", ["model", "api", "database"])
async def test_mcp_failure_after_progress(
    kind: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    registry = DatabaseRegistry()
    tools = Tools(Answers(registry), {"test": LOCAL})
    messages: list[str | None] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        messages.append(message)

    async def fail(
        name: str,
        slug: str,
        data: dict[str, object],
        client: str,
        progress: Callable[[str], Awaitable[None]],
    ) -> Never:
        await progress("started")
        if kind == "model":
            raise ModelError("model_api_error", DSN)
        if kind == "api":
            raise APIError(503, "notebook_unreachable", DSN)
        raise oracledb.DatabaseError(f"ORA-12541: {DSN}")

    monkeypatch.setattr(tools, "call", fail)
    server = create_server(tools, notebook="test")
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("ask", {"question": "test"}, progress_callback=on_progress)
    assert messages == ["started"] and result.isError
    assert MARKER not in result.model_dump_json()
    if kind == "database":
        assert "DatabaseError" in str(result.content) and "ORA-12541" in str(
            result.structuredContent
        )
    assert MARKER in caplog.text
    await registry.close()


@pytest.mark.usefixtures("channel_env")
async def test_inbound_retry_records_safe_database_failure(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from glm.channels.service import runtime
    from glm.channels.types import Inbound

    async def unavailable(*args: object, **kwargs: object) -> Never:
        raise oracledb.DatabaseError(f"ORA-03113: {DSN}")

    db.registry.settings.lease_seconds = 60
    await paired(db)
    channel = runtime(db.registry)
    monkeypatch.setattr(channel.answers, "prepare", unavailable)
    receipt = await channel.receive("tg", Inbound(id="retry", chat="123", text="Ask today"))
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    async with db.connection() as conn:
        job = present(await jobs.get(conn, receipt["job_id"]))
    async with client_for(db) as client:
        response = await client.get(f"{ROOT}/jobs/{job.id}", headers=OWNER)
    assert response.status_code == 200 and job.state == "queued" and job.attempts == 1
    assert MARKER not in job.model_dump_json() + response.text
    assert "DatabaseError" in response.text and "ORA-03113" in response.text
    assert MARKER in caplog.text


async def test_cloud_start_rejects_provider_detail_after_fixed_sentence(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from glm.cloud.models import CloudError
    from glm.cloud.service import CloudService

    async def fail(*args: object, **kwargs: object) -> Never:
        raise CloudError(f"Database is not Always Free; {DSN}")

    monkeypatch.setattr(CloudService, "change_state", fail)
    async with client_for(db) as client:
        response = await client.post(f"{ROOT}/cloud/start", headers=OWNER)
    assert response.status_code == 409
    assert MARKER not in response.text and "not Always Free" not in response.text
    assert MARKER in caplog.text


async def test_purge_failure_in_report_digest_and_notification(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = (await seed(db.registry, db.slug, [("Old", "Expired source.")]))[0][0]
    async with db.connection() as conn, transaction(conn):
        await sources.soft_delete(conn, source.id)
        await execute(
            conn,
            "update sources set deleted_at=systimestamp-interval '45' day where id=:id",
            {"id": source.id},
        )

    error = oracledb.DatabaseError(f"ORA-02292: {MARKER}")

    async def fail(*args: object) -> Never:
        raise error

    monkeypatch.setattr(ingestion, "delete", fail)
    monkeypatch.setattr("glm.learn.digest.discover", lambda: {"channel.notify": object()})
    result = await run(
        db, Policy(watches=False, gaps=False, guides=False, overview=False, quality=False)
    )
    async with db.connection() as conn:
        digest = (await ingestion.version(conn, result["digest_source_id"]))["text_content"]
        notification = present(
            await one(conn, "select payload from jobs where kind='channel.notify'")
        )
    async with client_for(db) as client:
        response = await client.get(f"{ROOT}/learn/runs", headers=OWNER)
    assert response.status_code == 200
    assert result["report"]["errors"] == [f"purge {source.id}: {public_database_error(error)}"]
    assert MARKER not in str(result) + response.text + digest + str(notification)
    for text in (response.text, digest, notification["payload"]["body_markdown"]):
        assert f"purge {source.id}" in text and "DatabaseError" in text
    assert any(r.exc_info and r.exc_info[1] is error and r.exc_info[2] for r in caplog.records)


async def test_database_timeout_for_owner(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: object) -> Never:
        raise TimeoutError(DSN)

    monkeypatch.setattr("glm.db.lifecycle.initialize", fail)
    async with client_for(db) as client:
        response = await client.post(f"{ROOT}/init", json={"title": "Test"}, headers=OWNER)
    assert response.status_code == 503 and response.json()["code"] == "database_error"
    assert MARKER not in response.text and MARKER in caplog.text
    assert "try again later" in response.json()["detail"]


async def test_evaluation_failure_journal(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from glm.evaluate.build import build
    from glm.evaluate.dataset import Dataset
    from glm.evaluate.runners import EvaluationAnswers, run_answers

    async def fail(*args: object, **kwargs: object) -> Never:
        raise RuntimeError(DSN)

    ModelSettings().models_file.write_text(
        '[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    dataset = Dataset().subset(["en-01"])
    await build(db.registry, db.slug, dataset)
    monkeypatch.setattr(EvaluationAnswers, "prepare", fail)
    output = tmp_path / "results.json"
    result = await run_answers(db.registry, db.slug, dataset, model="fake", output=output, sample=1)
    error = result["results"][0]["error"]
    assert MARKER not in output.read_text() + str(result) and MARKER in caplog.text
    assert error == {
        "code": "answer_failed",
        "detail": "Background operation failed (RuntimeError)",
    }


@pytest.mark.parametrize(
    "message",
    [
        "Could not fetch URL (ConnectError); check that it is reachable and public",
        "Learning fetch exceeds per-page byte limit",
        "Learning fetch failed (ReadTimeout); retry after backoff",
        "Document contains only headings; add source text below a heading",
        "A table row exceeds the embedding window; shorten or split the row",
        "Heading or unbroken input leaves no room for source text",
        "Embedding window must allow at least 80 tokens",
        "Input is binary or its text encoding could not be determined",
        "Document type declarations are not supported",
        "Page 12 is out of range (1..8)",
        "Source has 1 page, which exceeds the OCR limit of 0 pages (GLM_OCR_MAX_PAGES)",
    ],
)
def test_actionable_extraction_failures(message: str) -> None:
    from glm.ingest.extract import ExtractionError
    from glm.jobs.errors import public_failure

    assert public_failure(ExtractionError(message), "Job failed") == message
    for invalid in ("bad name", "9Bad", "x" * 65, "Error)\n" + MARKER, "path/to/file"):
        unsafe = message.replace("ConnectError", invalid).replace("ReadTimeout", invalid)
        if unsafe != message:
            assert (
                public_failure(ExtractionError(unsafe), "Job failed")
                == "Job failed (ExtractionError)"
            )
    assert (
        public_failure(ExtractionError(message + DSN), "Job failed")
        == "Job failed (ExtractionError)"
    )
