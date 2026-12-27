"""Bounded archive checks. The disposable verifier never receives a secret in its environment."""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from glm.asyncio_tools import protected


async def inspect(path: Path, secret_file: Path | None, seconds: float) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if k != "GLM_ARCHIVE_PASSPHRASE"}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "glm.ops.backups",
        str(path),
        str(secret_file or ""),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        async with asyncio.timeout(seconds):
            out, _ = await process.communicate()
        return json.loads(out) if process.returncode == 0 else {"verified": False}
    except TimeoutError:
        return {"verified": None, "reason": "deadline"}
    finally:
        if process.returncode is None:
            process.kill()
        await protected(process.wait())


async def unit_results(seconds: float) -> list[tuple[str, str]]:
    """Read results of owned backup units; never change systemd state."""
    from glm.ops.service import MARKER

    result = []
    units = [
        (path, flags)
        for directory, flags in [
            (Path.home() / ".config/systemd/user", ["--user"]),
            (Path("/etc/systemd/system"), []),
        ]
        for path in directory.glob("*-backup.service")
    ]
    for path, flags in units:
        try:
            owned = not path.is_symlink() and path.read_text().startswith(MARKER)
        except (OSError, UnicodeDecodeError):
            # Another program's unit that this account cannot read is not ours.
            continue
        if not owned:
            continue
        try:
            process = await asyncio.create_subprocess_exec(
                "systemctl",
                *flags,
                "show",
                path.name,
                "--property=Result",
                "--value",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            continue
        try:
            async with asyncio.timeout(seconds):
                out, _ = await process.communicate()
            if process.returncode == 0 and out.strip():
                result.append((path.name, out.decode().strip()))
        except TimeoutError:
            result.append((path.name, "status check timed out"))
        finally:
            if process.returncode is None:
                process.kill()
            await protected(process.wait())
    return result


def main() -> None:
    from glm.archive.container import ENCRYPTED, MAGIC
    from glm.archive.verify import verify_file

    path = Path(sys.argv[1])
    result: dict[str, Any] = {"verified": False, "encrypted": None, "with_credentials": None}
    try:
        with path.open("rb") as file:
            preamble = file.read(len(MAGIC) + 1)
        if len(preamble) != len(MAGIC) + 1 or not preamble.startswith(MAGIC):
            raise ValueError("Invalid archive")
        result["encrypted"] = bool(preamble[-1] & ENCRYPTED)
        secret = None
        if result["encrypted"]:
            if not sys.argv[2]:
                result.update(verified=None, reason="passphrase_required")
                print(json.dumps(result))
                return
            secret = Path(sys.argv[2]).expanduser().read_text().splitlines()[0]
        manifest = verify_file(path, secret)
        result.update(verified=True, with_credentials=not manifest["without_credentials"])
    except Exception:
        # Archive/parser errors and paths can contain private notebook information.
        pass
    print(json.dumps(result))


if __name__ == "__main__":
    main()
