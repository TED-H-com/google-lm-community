"""A failed probe or disconnected caller must not strand concurrent checks."""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cloud_support import FakeCloud

from glm import asyncio_tools
from glm.cloud.models import CloudDatabase
from glm.cloud.service import CloudService
from glm.db.registry import DatabaseRegistry
from glm.llm.base import Final
from glm.llm.settings import ModelSettings
from glm.ops.doctor import Doctor


def _cloud_service(registry: DatabaseRegistry) -> CloudService:
    api = FakeCloud()
    for name in ("waiting", "failure"):
        api.databases[name] = CloudDatabase(
            id=name,
            compartment_id="test",
            display_name=name,
            db_name=name,
            db_version="26ai",
            lifecycle_state="AVAILABLE",
            is_free_tier=True,
        )

    async def factory(*args: object) -> FakeCloud:
        return api

    return CloudService(registry, factory=factory)


@pytest.mark.parametrize("site", ["storage", "doctor", "backups", "profiles"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_check_cleanup(
    site: str, cancel: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise the ordinary failure as well as cancellation while its siblings unwind.
    if not cancel:
        await _check_cleanup(site, cancel, tmp_path, monkeypatch, interrupt=False)
    await _check_cleanup(site, cancel, tmp_path, monkeypatch, interrupt=True)


async def _check_cleanup(
    site: str, cancel: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, interrupt: bool
) -> None:
    started = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()
    registry = DatabaseRegistry()

    async def waiting(*args: object) -> None:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if interrupt:
                # A second cancellation must reach only the caller, never this cleanup.
                asyncio.get_running_loop().call_soon(caller.cancel)
            for _ in range(5):
                await asyncio.sleep(0)
            finished.set()
            raise

    async def failure(*args: object) -> None:
        await started.wait()
        if cancel:
            await release.wait()
        raise RuntimeError("probe failed")

    doctor = Doctor(registry=registry)
    if site == "doctor":
        monkeypatch.setattr("glm.ops.doctor.discover", lambda: {})
        monkeypatch.setattr(doctor, "service", waiting)
        monkeypatch.setattr(doctor, "model_checks", failure)
        caller = asyncio.create_task(doctor._run_once())
    elif site == "backups":
        doctor.options.backup_dir = tmp_path

        async def inspect(path: Path, *args: object) -> None:
            await (waiting if path.name == "waiting" else failure)()

        async def no_other_probes(*args: object) -> None:
            pass

        monkeypatch.setattr(doctor, "bounded", no_other_probes)
        monkeypatch.setattr("glm.archive.backup.backups_of", lambda root, slug: [root / slug])
        monkeypatch.setattr("glm.archive.backup.backup_timestamp", lambda *args: datetime.now(UTC))
        monkeypatch.setattr("glm.ops.backups.inspect", inspect)
        caller = asyncio.create_task(doctor.service(True, ["waiting", "failure"]))
    elif site == "profiles":
        ModelSettings().models_file.write_text(
            '[profiles.waiting]\nprovider="fake"\n[profiles.failure]\nprovider="fake"\n'
        )
        original = doctor.add

        def add(key: str, *args, **kwargs) -> None:
            if key == "models.profile.failure" and not cancel:
                raise RuntimeError("probe failed")
            original(key, *args, **kwargs)

        async def stream(*args: object) -> AsyncIterator[Final]:
            await waiting()
            yield Final("ok")

        monkeypatch.setattr(doctor, "add", add)
        monkeypatch.setattr("glm.llm.fake.FakeModel.stream", stream)
        caller = asyncio.create_task(doctor.model_checks(True))
    else:

        async def storage(database: CloudDatabase, entries: object) -> None:
            await (waiting if database.id == "waiting" else failure)()

        service = _cloud_service(registry)
        monkeypatch.setattr(service, "_storage", storage)
        caller = asyncio.create_task(service.databases("test"))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            if cancel:
                caller.cancel()
            with pytest.raises(asyncio.CancelledError if interrupt else RuntimeError):
                await caller
            assert finished.is_set()
    finally:
        release.set()
        await registry.close()


def _assert_logged_once(caplog: pytest.LogCaptureFixture, error: Exception) -> None:
    failures = [r for r in caplog.records if r.exc_info and r.exc_info[1] is error]
    assert len(failures) == 1
    assert failures[0].levelno == logging.WARNING
    assert failures[0].exc_info and failures[0].exc_info[2] is not None


@pytest.mark.parametrize("site", ["checks", "storage", "doctor"])
async def test_stalled_cleanup(
    site: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    grace = 0.05
    monkeypatch.setattr(asyncio_tools, "CLEANUP_GRACE_SECONDS", grace)
    registry = DatabaseRegistry()
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    ended = asyncio.Event()
    late_error = ValueError("late probe failure")

    async def stalled(*args: object) -> None:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise late_error from None
        finally:
            ended.set()

    async def fail() -> None:
        await started.wait()
        raise RuntimeError("probe failed")

    async def run() -> None:
        if site == "doctor":
            doctor = Doctor(registry=registry)
            doctor.options.doctor_total_seconds = 0.25
            monkeypatch.setattr("glm.ops.doctor.discover", lambda: {})
            monkeypatch.setattr(doctor, "service", stalled)
            monkeypatch.setattr(doctor, "model_checks", lambda *args: release.wait())
            report = await doctor._run_once()
            assert any(c.id == "deadline" and "service" in c.message["en"] for c in report.checks)
        elif site == "storage":
            service = _cloud_service(registry)

            async def storage(database: CloudDatabase, entries: object) -> None:
                if database.id == "waiting":
                    await stalled()
                else:
                    await release.wait()

            monkeypatch.setattr(service, "_storage", storage)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.25):
                    await service.databases("test")
        else:
            with pytest.raises(RuntimeError, match="probe failed"):
                await asyncio_tools.run_checks([stalled(), fail()])

    caller = asyncio.create_task(run())
    try:
        async with asyncio.timeout(5):
            await cleaning.wait()
        # An event holds the sibling indefinitely. A separate watchdog cannot be
        # swallowed by the very cleanup under test.
        done, _ = await asyncio.wait([caller], timeout=grace + 1)
        assert caller in done, "diagnostic caller blocked on stalled cleanup"
        await caller
        assert not ended.is_set()
        assert caplog.messages.count("Task cleanup timed out") == 1
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
        await registry.close()
    async with asyncio.timeout(5):
        await ended.wait()
        await asyncio.sleep(0)  # Run the late exception callback.
    _assert_logged_once(caplog, late_error)


@pytest.mark.parametrize("doctor_run", [False, True])
async def test_secondary_check_failures(
    doctor_run: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    registry = DatabaseRegistry()
    primary = RuntimeError("first failure")
    secondary = ValueError("second failure")
    cleanup_error = LookupError("cleanup failure")

    async def first(*args: object) -> None:
        raise primary

    async def second(*args: object) -> None:
        raise secondary

    async def cleanup() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            raise cleanup_error

    try:
        with pytest.raises(RuntimeError) as caught:
            if doctor_run:
                doctor = Doctor(registry=registry)
                monkeypatch.setattr("glm.ops.doctor.discover", lambda: {})
                monkeypatch.setattr(doctor, "service", first)
                monkeypatch.setattr(doctor, "model_checks", second)
                await doctor._run_once()
            else:
                await asyncio_tools.run_checks([first(), second(), cleanup()])
        assert caught.value is primary
        assert not any(r.exc_info and r.exc_info[1] is primary for r in caplog.records)
        _assert_logged_once(caplog, secondary)
        if not doctor_run:
            _assert_logged_once(caplog, cleanup_error)
    finally:
        await registry.close()
