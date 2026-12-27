"""Backup coverage per notebook, read from the backup directory without a database."""

from pathlib import Path

from archive_support import FAST
from conftest import Sandbox

from glm.archive.backup import stamp
from glm.archive.export import export_file
from glm.ops.doctor import Doctor
from glm.ops.settings import OpsSettings


def entries(doctor: Doctor, slug: str | None = None):
    return [c for c in doctor.report.checks if c.id == "service.backup" and c.notebook == slug]


async def test_doctor_detects_a_numbered_backup(db: Sandbox, tmp_path: Path) -> None:
    path = tmp_path / f"{db.slug}-{stamp()}-10.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)
    doctor = Doctor(options=OpsSettings(backup_dir=tmp_path))
    try:
        await doctor.service(False, [db.slug])
        [entry] = entries(doctor, db.slug)
        assert entry.metrics.get("state") != "no_backup"
        assert entry.metrics["file"] == str(path)
        assert entry.metrics["verified"] is True
    finally:
        await doctor.registry.close()


async def test_backup_prefix_collision_and_unfinished_file(tmp_path: Path) -> None:
    """`alpha-extra-…` is another notebook's backup and `alpha-not-completed.glma` is not a
    finished backup's name: neither may be counted as a backup of `alpha`."""
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "alpha-extra-20261110T033000Z.glma").write_bytes(b"archive")
    (backups / "alpha-not-completed.glma").write_bytes(b"partial")
    doctor = Doctor(options=OpsSettings(backup_dir=backups))
    await doctor.service(False, ["alpha", "alpha-extra"])
    [alpha] = entries(doctor, "alpha")
    assert alpha.metrics["state"] == "no_backup" and alpha.status == "warning"
    [extra] = entries(doctor, "alpha-extra")
    assert extra.metrics["file"].endswith("alpha-extra-20261110T033000Z.glma")
    # Eight bytes are not an archive: the newest backup is reported as failing verification.
    assert extra.status == "failure" and extra.metrics["verified"] is False


async def test_backup_credentials_are_configuration_not_archive_attestation(tmp_path: Path) -> None:
    """A configured passphrase says what future backups will be; it says nothing about the
    archive that is there, and a passphrase file that is gone is a failure."""
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "alpha-20261110T033000Z.glma").write_bytes(b"old-unencrypted-archive")
    passphrase = tmp_path / "passphrase"
    passphrase.write_text("a-new-secret")
    doctor = Doctor(options=OpsSettings(backup_dir=backups, archive_passphrase_file=passphrase))
    await doctor.service(False, ["alpha"])
    [configuration] = entries(doctor)
    assert configuration.status == "ok"
    assert "future backups" in configuration.message["en"].lower()
    [alpha] = entries(doctor, "alpha")
    assert alpha.metrics.get("with_credentials") is not True
    assert "includes credentials" not in alpha.message["en"]
    assert "包含憑證" not in alpha.message["zh-Hant"].replace("不含憑證", "")
    assert "a-new-secret" not in str(doctor.report.model_dump())

    passphrase.unlink()
    doctor = Doctor(options=OpsSettings(backup_dir=backups, archive_passphrase_file=passphrase))
    await doctor.service(False, ["alpha"])
    failed = [c for c in entries(doctor) if c.status == "failure"]
    assert len(failed) == 1
    assert failed[0].action and "GLM_ARCHIVE_PASSPHRASE_FILE" in failed[0].action["en"]
    assert "GLM_ARCHIVE_PASSPHRASE_FILE" in failed[0].action["zh-Hant"]


async def test_doctor_rejects_a_short_or_unreadable_passphrase_file(tmp_path: Path) -> None:
    """A configured passphrase file is healthy only when its first line can be used."""
    backups = tmp_path / "backups"
    backups.mkdir()
    secret = "xy7!q"
    short = tmp_path / "short-passphrase"
    short.write_text(secret + "\n")
    doctor = Doctor(options=OpsSettings(backup_dir=backups, archive_passphrase_file=short))
    try:
        await doctor.service(False, [])
    finally:
        await doctor.registry.close()
    [configuration] = entries(doctor)
    dumped = str(doctor.report.model_dump())
    assert secret not in dumped
    assert configuration.status == "failure", configuration.message
    assert "future backups are encrypted" not in configuration.message["en"].lower()
    assert configuration.message["zh-Hant"]

    blocked = tmp_path / "blocked-passphrase"
    blocked.write_text("long-enough-secret\n")
    blocked.chmod(0)
    try:
        try:
            blocked.read_text()
        except OSError:
            pass
        else:
            raise AssertionError("the passphrase file was still readable")
        blocked_doctor = Doctor(
            options=OpsSettings(backup_dir=backups, archive_passphrase_file=blocked)
        )
        try:
            await blocked_doctor.service(False, [])
        finally:
            await blocked_doctor.registry.close()
        [blocked_configuration] = entries(blocked_doctor)
        assert "long-enough-secret" not in str(blocked_doctor.report.model_dump())
        assert blocked_configuration.status == "failure", blocked_configuration.message
        assert "future backups are encrypted" not in blocked_configuration.message["en"].lower()
        assert blocked_configuration.message["zh-Hant"]
    finally:
        blocked.chmod(0o600)

    usable = tmp_path / "usable-passphrase"
    usable.write_text("abcdefgh\n")
    usable_doctor = Doctor(options=OpsSettings(backup_dir=backups, archive_passphrase_file=usable))
    try:
        await usable_doctor.service(False, [])
    finally:
        await usable_doctor.registry.close()
    [usable_configuration] = entries(usable_doctor)
    assert usable_configuration.status == "ok"
    assert "future backups" in usable_configuration.message["en"].lower()
    assert "abcdefgh" not in str(usable_doctor.report.model_dump())


async def test_doctor_reports_an_unreadable_passphrase_directory(tmp_path: Path) -> None:
    """A passphrase file under a directory this account cannot search is a failure, not a crash."""
    backups = tmp_path / "backups"
    backups.mkdir()
    locked = tmp_path / "locked_dir"
    locked.mkdir()
    secret = "long-enough-secret"
    passphrase = locked / "passphrase"
    passphrase.write_text(secret + "\n")
    locked.chmod(0o000)
    try:
        try:
            passphrase.stat()
        except PermissionError:
            pass
        else:
            raise AssertionError("the parent directory was still searchable")
        doctor = Doctor(options=OpsSettings(backup_dir=backups, archive_passphrase_file=passphrase))
        try:
            await doctor.service(False, [])
        finally:
            await doctor.registry.close()
        [configuration] = entries(doctor)
        dumped = str(doctor.report.model_dump())
        assert secret not in dumped
        assert configuration.status == "failure", configuration.message
        assert "cannot be read" in configuration.message["en"].lower()
        assert "無法讀取" in configuration.message["zh-Hant"]
    finally:
        locked.chmod(0o700)
