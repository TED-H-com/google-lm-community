"""Bounded stdin/stdout protocol to the same renderer the browser loads."""

import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from glm.pages.settings import PageSettings

VERSION = "glm-pages-1"
_PROBE_PAYLOAD = json.dumps(
    {"draft": "## Check\nOk.", "citations": {}, "options": {"lang": "en"}},
    ensure_ascii=False,
).encode()
type ProbeKey = tuple[str, int, str, int, int]
_PROBE_CACHE: dict[ProbeKey, str | None] = {}
_NODE_CACHE: dict[tuple[str, int], str | None] = {}
_ASSET_CACHE: dict[Path, tuple[tuple[int, int, int, int, int], str]] = {}
_URL_DECL = re.compile(r"--[\w-]+:[^;{}]*url\([^;{}]*;")
_NODE_VERSION_CHECK = (
    'if(Number(process.versions.node.split(".")[0])<24)'
    '{console.error("Node.js 24 or later is required; found "+process.versions.node);'
    "process.exit(1)}"
)


def _read_cached(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as file:
            stat = os.fstat(file.fileno())
            stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            cached = _ASSET_CACHE.get(path)
            if cached and cached[0] == stamp:
                return cached[1]
            text = file.read()
    except OSError:
        return None
    _ASSET_CACHE[path] = (stamp, text)
    return text


def _runtime_options(options: dict[str, Any]) -> dict[str, Any]:
    merged = dict(options)
    repo_root = Path(__file__).resolve().parents[4]
    if "tokensCss" not in merged:
        tokens = _read_cached(repo_root / "web/src/styles/tokens.css")
        if tokens:
            merged["tokensCss"] = _URL_DECL.sub("", tokens)
    if "notice" not in merged:
        notice = _read_cached(repo_root / "web/packages/page-renderer/NOTICE.txt")
        if notice:
            merged["notice"] = notice
    return merged


def _log_failure(returncode: int | None, stderr: bytes, *, timed_out: bool = False) -> str:
    err = stderr.decode("utf-8", errors="replace").strip()
    status = "ended at the time limit" if timed_out else f"code {returncode}"
    logging.getLogger(__name__).warning("Isolated page renderer failed (%s): %s", status, err)
    return err


def _format_failure(returncode: int | None, stderr: bytes) -> str:
    err = _log_failure(returncode, stderr)
    first = next((line.strip() for line in err.splitlines() if line.strip()), "")[:200]
    if any(
        tok in err
        for tok in ("--permission", "--allow-fs-read", "--jitless", "bad option", "Node.js 24")
    ):
        return "Node.js 24 or later is required for page rendering."
    if first:
        return "The isolated page renderer failed to start."
    return "The isolated page renderer exited without a result."


async def _communicate(
    proc: asyncio.subprocess.Process, budget: float, payload: bytes | None = None
) -> tuple[bytes, bytes]:
    comm = asyncio.create_task(proc.communicate(payload))
    timed_out = False
    try:
        async with asyncio.timeout(budget):
            return await asyncio.shield(comm)
    except TimeoutError:
        timed_out = True
        raise
    finally:
        if proc.returncode is None:
            proc.kill()
        err = b""
        try:
            if timed_out:
                _, err = await comm
        finally:
            if not comm.done():
                comm.cancel()
                await asyncio.gather(comm, return_exceptions=True)
            await proc.wait()
        if timed_out:
            _log_failure(proc.returncode, err, timed_out=True)


async def _check_node_version(node: str, budget: float) -> str | None:
    try:
        mtime = (await asyncio.to_thread(Path(node).stat)).st_mtime_ns
    except OSError:
        return "Node.js 24 or later is required for page rendering."
    cache_key = (node, mtime)
    if cache_key in _NODE_CACHE:
        return _NODE_CACHE[cache_key]
    try:
        proc = await asyncio.create_subprocess_exec(
            node,
            "-e",
            _NODE_VERSION_CHECK,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": str(Path(node).parent), "LANG": "C.UTF-8"},
        )
        _, err = await _communicate(proc, budget)
        result = _format_failure(proc.returncode, err) if proc.returncode else None
    except (TimeoutError, OSError):
        result = "Node.js 24 or later is required for page rendering."
    _NODE_CACHE[cache_key] = result
    return result


def _validate_probe(returncode: int | None, stdout: bytes, stderr: bytes) -> str | None:
    if returncode or not stdout or len(stdout) > 4 * 1024**2:
        return _format_failure(returncode, stderr)
    try:
        data = json.loads(stdout)
    except ValueError:
        _log_failure(returncode, stderr)
        return "The isolated page renderer returned invalid JSON."
    if not isinstance(data, dict) or not data.get("ok"):
        _log_failure(returncode, stderr)
        return "The isolated page renderer did not return a valid page."
    return None


class RendererUnavailable(Exception):
    pass


class Renderer:
    def __init__(self, settings: PageSettings | None = None) -> None:
        self.settings = settings or PageSettings()
        self.semaphore = asyncio.Semaphore(self.settings.page_concurrency)
        self._force_reprobe = False

    async def _prereqs(
        self,
    ) -> tuple[str | None, str | None, Path | None, ProbeKey | None]:
        reasons: list[str] = []
        node = await asyncio.to_thread(shutil.which, self.settings.page_node)
        if not node:
            reasons.append("Node.js 24 or later is required for page rendering.")
        else:
            node_err = await _check_node_version(node, self.settings.page_timeout)
            if node_err:
                reasons.append(node_err)
        bundle: Path | None = None
        mtime: int | None = None
        if not await asyncio.to_thread(self.settings.page_renderer.is_file):
            reasons.append("The page renderer is not built; run make web.")
        else:
            try:
                bundle = await asyncio.to_thread(self.settings.page_renderer.resolve)
                mtime = (await asyncio.to_thread(bundle.stat)).st_mtime_ns
            except OSError:
                reasons.append("The page renderer is not built; run make web.")
        if sys.platform != "linux":
            reasons.append("The isolated page renderer requires Linux seccomp.")
        else:
            try:
                lib = await asyncio.to_thread(ctypes.CDLL, "libseccomp.so.2")
                if not all(
                    hasattr(lib, fn)
                    for fn in (
                        "seccomp_init",
                        "seccomp_rule_add",
                        "seccomp_load",
                        "seccomp_release",
                    )
                ):
                    reasons.append("The isolated page renderer requires libseccomp.")
            except OSError:
                reasons.append("The isolated page renderer requires libseccomp.")
        if reasons or not node or not bundle or mtime is None:
            return " ".join(reasons), None, None, None
        try:
            node_mtime = (await asyncio.to_thread(Path(node).stat)).st_mtime_ns
        except OSError:
            return "Node.js 24 or later is required for page rendering.", None, None, None
        key = (node, node_mtime, str(bundle), mtime, self.settings.page_memory_mb)
        return None, node, bundle, key

    def _command(self, node: str, bundle: Path) -> list[str]:
        return [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("sandbox.py")),
            node,
            "--permission",
            f"--allow-fs-read={bundle}",
            "--jitless",
            "--disallow-code-generation-from-strings",
            f"--max-old-space-size={self.settings.page_memory_mb}",
            str(bundle),
        ]

    def _invalidate(self, key: ProbeKey | None) -> None:
        self._force_reprobe = True
        if key is not None:
            _PROBE_CACHE.pop(key, None)

    async def unavailable(self) -> str | None:
        return await self.check()

    async def check(self) -> str | None:
        reason, node, bundle, key = await self._prereqs()
        if reason or not node or not bundle or not key:
            return reason
        if not self._force_reprobe and key in _PROBE_CACHE:
            return _PROBE_CACHE[key]
        async with self.semaphore:
            if not self._force_reprobe and key in _PROBE_CACHE:
                return _PROBE_CACHE[key]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self._command(node, bundle),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={"PATH": str(Path(node).parent), "LANG": "C.UTF-8"},
                    limit=2 * 1024**2,
                )
                out, err = await _communicate(proc, self.settings.page_timeout, _PROBE_PAYLOAD)
                result = _validate_probe(proc.returncode, out, err)
            except TimeoutError:
                result = "The isolated page renderer timed out during startup check."
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Isolated page renderer failed to start", exc_info=exc
                )
                result = "The isolated page renderer failed to start."
        _PROBE_CACHE[key] = result
        self._force_reprobe = False
        return result

    async def render(self, draft: str, citations: dict[str, Any], **options: Any) -> dict[str, Any]:
        reason, node, bundle, key = await self._prereqs()
        if not reason and key is not None and not self._force_reprobe and _PROBE_CACHE.get(key):
            reason = _PROBE_CACHE[key]
        if reason or not node or not bundle:
            raise RendererUnavailable(reason or "Page rendering is unavailable.")
        payload = json.dumps(
            {"draft": draft, "citations": citations, "options": _runtime_options(options)},
            ensure_ascii=False,
        ).encode()
        if len(payload) > 2 * 1024**2:
            return {
                "ok": False,
                "errors": [
                    {
                        "line": 1,
                        "component": "limit",
                        "message": "Input exceeds 2 MiB",
                        "example": "Use fewer passages.",
                    }
                ],
            }
        async with self.semaphore:
            proc = await asyncio.create_subprocess_exec(
                *self._command(node, bundle),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={"PATH": str(Path(node).parent), "LANG": "C.UTF-8"},
                limit=2 * 1024**2,
            )
            err = b""
            try:
                out, err = await _communicate(proc, self.settings.page_timeout, payload)
                if proc.returncode or len(out) > 4 * 1024**2:
                    self._invalidate(key)
                    raise RendererUnavailable(_format_failure(proc.returncode, err))
                result = json.loads(out)
                if (
                    not isinstance(result, dict)
                    or not isinstance(result.get("ok"), bool)
                    or (not result["ok"] and not isinstance(result.get("errors"), list))
                ):
                    raise ValueError("Invalid renderer response")
                if key is not None:
                    _PROBE_CACHE[key] = None
                    self._force_reprobe = False
                return result
            except TimeoutError:
                return {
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
            except ValueError as exc:
                _log_failure(proc.returncode, err)
                self._invalidate(key)
                raise RendererUnavailable("Page rendering failed.") from exc
            except OSError as exc:
                self._invalidate(key)
                raise RendererUnavailable("Page rendering failed.") from exc
