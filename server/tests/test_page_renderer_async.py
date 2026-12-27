"""Renderer probes must leave the server event loop responsive on cold hosts."""

import asyncio
import inspect
import sys
import time
from pathlib import Path

import pytest

from glm.pages.renderer import Renderer
from glm.pages.settings import PageSettings


@pytest.mark.parametrize("operation", ["check", "unavailable", "render"])
async def test_slow_node_keeps_ticking(tmp_path: Path, operation: str) -> None:
    node = tmp_path / "node"
    node.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(2)\nprint('{{\"ok\":true}}')\n")
    node.chmod(0o755)
    renderer = Renderer(PageSettings(page_node=str(node)))
    ticks: list[float] = []

    async def tick() -> None:
        while True:
            ticks.append(time.perf_counter())
            await asyncio.sleep(0.05)

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    started = time.perf_counter()
    try:
        value = (
            getattr(renderer, operation)("draft", {})
            if operation == "render"
            else getattr(renderer, operation)()
        )
        result = await value if inspect.isawaitable(value) else value
        assert result == ({"ok": True} if operation == "render" else None)
    finally:
        ticks.append(time.perf_counter())
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)
    gap = max(b - a for a, b in zip(ticks, ticks[1:], strict=False))
    print(
        f"{operation}: elapsed={time.perf_counter() - started:.3f}s "
        f"ticks={len(ticks)} max_gap={gap:.3f}s"
    )
    assert len(ticks) >= 40
    assert gap < 0.5, "Node probe blocked the event loop"


async def test_probe_cache_tracks_node_and_bundle(tmp_path: Path) -> None:
    node, bundle, calls = (tmp_path / name for name in ("node", "bundle.mjs", "calls"))
    node.write_text(f"""#!{sys.executable}
from pathlib import Path
with Path({str(calls)!r}).open("a") as f: f.write("call\\n")
print('{{"ok":true}}')
""")
    node.chmod(0o755)
    bundle.write_text("bundle")
    renderer = Renderer(PageSettings(page_node=str(node), page_renderer=bundle))
    assert await renderer.check() is None
    assert len(calls.read_text().splitlines()) == 2
    assert await renderer.check() is None
    assert len(calls.read_text().splitlines()) == 2
    bundle.write_text("changed bundle")
    assert await renderer.check() is None
    assert len(calls.read_text().splitlines()) == 3
    node.write_text(node.read_text() + "# changed binary\n")
    assert await renderer.check() is None
    assert len(calls.read_text().splitlines()) == 5
