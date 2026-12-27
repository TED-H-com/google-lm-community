"""SSE framing with heartbeat comments and iterator cancellation on disconnect."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import StreamingResponse

from glm.asyncio_tools import END, IDLE, StreamPump
from glm.dto import JsonObject


@dataclass(frozen=True)
class Event:
    name: str
    data: JsonObject

    def encode(self) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", self.name):
            raise ValueError("SSE event names must not contain framing characters")
        return f"event: {self.name}\ndata: {json.dumps(self.data, ensure_ascii=False)}\n\n"


def stream(
    request: Request, events: AsyncIterator[Event], heartbeat_seconds: float = 15
) -> StreamingResponse:
    if heartbeat_seconds <= 0:
        raise ValueError("heartbeat_seconds must be positive")

    async def frames() -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        last = loop.time()
        async with StreamPump(events) as pump:
            while not await request.is_disconnected():
                event = await pump.poll(min(heartbeat_seconds, 1))
                if event is END:
                    break
                if event is IDLE:
                    if loop.time() - last >= heartbeat_seconds:
                        yield ": heartbeat\n\n"
                        last = loop.time()
                    continue
                yield event.encode()
                last = loop.time()

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
