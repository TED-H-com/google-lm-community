"""Progress a person can read: one notification per stage, then at most one every few seconds."""

import time
from collections.abc import Awaitable, Callable

LABELS = {
    "planning": ("Planning the search", "正在規劃搜尋"),
    "searching": ("Searching the notebook", "正在搜尋筆記本"),
    "writing": ("Writing", "正在撰寫"),
}


class Progress:
    """Turns the answer service's `progress` events (and the time between them) into
    MCP progress messages: "Searching the notebook", "Writing — 12 s" or "正在撰寫 — 12 秒"."""

    def __init__(
        self,
        send: Callable[[str], Awaitable[None]],
        chinese: bool,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.send, self.chinese, self.interval, self.clock = send, chinese, interval, clock
        self.current: str | None = None
        self.stage_started = 0.0
        self.last = 0.0
        self.sent = 0

    def message(self) -> str:
        en, zh = LABELS.get(self.current or "", (self.current or "Working", "處理中"))
        elapsed = int(self.clock() - self.stage_started)
        if elapsed < 1:
            return zh if self.chinese else en
        return f"{zh} — {elapsed} 秒" if self.chinese else f"{en} — {elapsed} s"

    async def _emit(self) -> None:
        self.last = self.clock()
        self.sent += 1
        await self.send(self.message())

    async def stage(self, name: str) -> None:
        """A service `progress` event: notify on a new stage, else treat it as a tick."""
        if name != self.current:
            self.current, self.stage_started = name, self.clock()
            await self._emit()
        else:
            await self.tick()

    async def tick(self) -> None:
        """Time passed or text arrived; notify only if the interval has elapsed."""
        if self.current is not None and self.clock() - self.last >= self.interval:
            await self._emit()
