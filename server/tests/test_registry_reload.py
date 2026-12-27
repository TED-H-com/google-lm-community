import asyncio
import threading
import tomllib
from pathlib import Path
from typing import BinaryIO

import pytest

from glm.config import Settings
from glm.db.registry import DatabaseRegistry


async def test_next_call_reads_changed_bootstrap_off_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "databases.toml"
    original = '[databases.test]\ndsn="localhost/test"\nuser="first"\npassword_env="TEST_ONLY"\n'
    path.write_text(original)
    registry = DatabaseRegistry(Settings(databases_file=path))
    assert (await registry.entries())["test"].user == "first"

    loop_thread = threading.get_ident()
    load = tomllib.load

    def checked_load(file: BinaryIO):
        assert threading.get_ident() != loop_thread
        assert not registry._lock.locked()
        return load(file)

    monkeypatch.setattr(tomllib, "load", checked_load)
    path.write_text(original.replace("first", "second"))
    assert (await registry.entries())["test"].user == "second"
    path.unlink()
    assert await registry.entries() == {}
    await registry.close()


async def test_registry_file_checks_stay_off_loop_and_outside_pool_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "databases.toml"
    password = tmp_path / "password"
    password.write_text("unused")
    path.write_text(
        '[databases.test]\ndsn="localhost/test"\nuser="first"\n'
        f'password_file="{password}"\nwallet_dir="{tmp_path / "wallet"}"\n'
    )
    registry = DatabaseRegistry(Settings(databases_file=path))
    loop_thread = threading.get_ident()
    seen: set[Path] = set()
    stat = Path.stat
    read_text = Path.read_text

    def check(file: Path) -> None:
        if file in (path, password) or file.parent == tmp_path / "wallet":
            assert threading.get_ident() != loop_thread
            assert not registry._lock.locked()
            seen.add(file)

    def checked_stat(file: Path, **kwargs):
        check(file)
        return stat(file, **kwargs)

    def checked_read(file: Path, **kwargs):
        check(file)
        return read_text(file, **kwargs)

    monkeypatch.setattr(Path, "stat", checked_stat)
    monkeypatch.setattr(Path, "read_text", checked_read)
    try:
        await registry.entries()
        seen.clear()
        await registry.pool("test")  # constructs an unopened pool
        assert {path, password, tmp_path / "wallet/ewallet.pem"} <= seen
    finally:
        await registry.close()


async def test_stalled_reader_cannot_roll_back_a_newer_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "databases.toml"
    content = '[databases.test]\ndsn="localhost/test"\nuser="old"\npassword_env="TEST_ONLY"\n'
    path.write_text(content)
    registry = DatabaseRegistry(Settings(databases_file=path))
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    load = tomllib.load

    def paused(file: BinaryIO):
        data = load(file)
        if data["databases"]["test"]["user"] == "old":
            loop.call_soon_threadsafe(started.set)
            assert resume.wait(5)
        return data

    monkeypatch.setattr(tomllib, "load", paused)
    reader = asyncio.create_task(registry.entries())
    try:
        await asyncio.wait_for(started.wait(), 2)
        path.write_text(content.replace("old", "new"))
        assert (await asyncio.wait_for(registry.entries(), 2))["test"].user == "new"
        resume.set()
        assert (await reader)["test"].user == "new"
    finally:
        resume.set()
        await asyncio.gather(reader, return_exceptions=True)
        await registry.close()


async def test_file_rotation_during_checkout_retries_before_building_a_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "databases.toml"
    password = tmp_path / "password"
    password.write_text("old")
    path.write_text(
        f'[databases.test]\ndsn="localhost/test"\nuser="first"\npassword_file="{password}"\n'
    )
    registry = DatabaseRegistry(Settings(databases_file=path))
    read = Path.read_text
    reads = 0

    def rotate(file: Path, **kwargs):
        nonlocal reads
        value = read(file, **kwargs)
        if file == password:
            reads += 1
            if reads == 1:
                file.write_text("replacement")
        return value

    monkeypatch.setattr(Path, "read_text", rotate)
    try:
        pool = await registry.pool("test")
        assert reads == 2
        assert await registry.pool("test") is pool
    finally:
        await registry.close()
