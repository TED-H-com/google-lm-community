"""Public HTTP observations shared by the gateway seam and released-client tests."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

BASE = "/api/v1/notebooks/test"


async def eventually[T](
    read: Callable[[], Awaitable[T]],
    accept: Callable[[T], bool],
    label: str,
) -> T:
    deadline = time.monotonic() + 90
    while True:
        value = await read()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {label}: {str(value)[:2000]}")
        await asyncio.sleep(0.2)


class NotebookAPI:
    def __init__(self, http: httpx.AsyncClient, token: str = "test-owner") -> None:
        self.http, self.token = http, token

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return await self.http.request(
            method,
            BASE + path,
            auth=None,
            headers={"Authorization": f"Bearer {self.token}"},
            **kwargs,
        )

    async def json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = await self.request(method, path, **kwargs)
        assert response.status_code in {200, 201, 202}, response.text
        return response.json()

    async def sources(self) -> list[dict[str, Any]]:
        result = await self.json("GET", "/sources", params={"limit": 200})
        assert result["next_cursor"] is None  # These fixtures fit on a single page.
        return result["items"]

    async def ready(self, count: int) -> list[dict[str, Any]]:
        return await eventually(
            self.sources,
            lambda items: len(items) == count and all(s["status"] == "ready" for s in items),
            f"{count} ready sources",
        )

    async def search(self, query: str, source_id: str | None = None) -> list[dict[str, Any]]:
        result = await self.json(
            "POST",
            "/search",
            json={
                "query": query,
                "mode": "text",  # Exact absence checks must not admit vector-only neighbors.
                "source_ids": [source_id] if source_id else None,
            },
        )
        return result["hits"]

    async def found(self, query: str, source_id: str | None = None) -> list[dict[str, Any]]:
        return await eventually(lambda: self.search(query, source_id), bool, f"search: {query}")

    async def assert_hit_content(self, hit: dict[str, Any]) -> None:
        chunk = hit["chunk"]
        content = await self.json(
            "GET",
            f"/sources/{chunk['source_id']}/content",
            params={
                "version": chunk["version"],
                "start": chunk["char_start"],
                "end": chunk["char_end"],
            },
        )
        assert content["text"] == chunk["text"]
        assert content["end"] - content["start"] == len(chunk["text"])

    async def assert_managed(self, source_id: str) -> None:
        response = await self.request(
            "PUT", f"/sources/{source_id}/text", json={"text": "Must not overwrite Joplin"}
        )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "source_managed"
