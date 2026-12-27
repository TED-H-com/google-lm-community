"""Only query text leaves the notebook. Search results remain untrusted candidates."""

import json
from typing import Protocol
from urllib.parse import urlencode

from pydantic import BaseModel, Field

from glm.ingest.fetch import canonical_url
from glm.learn.fetch import Fetcher
from glm.learn.settings import LearnSettings


class SearchItem(BaseModel):
    url: str
    title: str = Field(default="", max_length=1000)
    snippet: str = Field(default="", max_length=8000)
    entry_id: str | None = Field(default=None, max_length=1000)


class SearchProvider(Protocol):
    async def search(self, query: str, limit: int) -> list[SearchItem]: ...


class FakeSearchProvider:
    def __init__(self, items: list[SearchItem] | None = None) -> None:
        self.items = (
            items
            if items is not None
            else [
                SearchItem.model_validate(x) for x in json.loads(LearnSettings().learn_fake_results)
            ]
        )

    async def search(self, query: str, limit: int) -> list[SearchItem]:
        return self.items[:limit]


class SearXNGProvider:
    def __init__(self, fetcher: Fetcher, base_url: str) -> None:
        self.fetcher, self.base_url = fetcher, canonical_url(base_url).rstrip("/")
        self.last_skipped = 0

    async def search(self, query: str, limit: int) -> list[SearchItem]:
        url = self.base_url + "/search?" + urlencode({"q": query, "format": "json"})
        doc = await self.fetcher.get(url, robots=False, trusted_service=True)
        try:
            result = json.loads(doc.data)
            raw_items = result["results"]
            if not isinstance(raw_items, list):
                raise TypeError("results must be a list")
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                "SearXNG did not return valid JSON search results; enable its JSON format"
            ) from exc
        items: list[SearchItem] = []
        skipped = 0
        for x in raw_items:
            if len(items) >= limit:
                break
            try:
                if not isinstance(x, dict):
                    raise TypeError("entry must be an object")
                items.append(
                    SearchItem(
                        url=canonical_url(str(x["url"])),
                        title=str(x.get("title", ""))[:1000],
                        snippet=str(x.get("content", ""))[:8000],
                    )
                )
            except Exception:
                skipped += 1
        self.last_skipped = skipped
        return items


def has_provider() -> bool:
    settings = LearnSettings()
    if settings.learn_search_provider == "fake":
        return True
    return bool(settings.searxng_url)


def provider(fetcher: Fetcher) -> SearchProvider:
    settings = LearnSettings()
    if settings.learn_search_provider == "fake":
        return FakeSearchProvider()
    if not settings.searxng_url:
        raise ValueError("Configure GLM_SEARXNG_URL before enabling search watches or gap searches")
    return SearXNGProvider(fetcher, settings.searxng_url)
