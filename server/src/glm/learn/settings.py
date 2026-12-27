"""Learning policy is notebook-local; deployment settings contain only service endpoints."""

from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from glm.dto import RequestBody, ScheduleSpec
from glm.ingest.fetch import canonical_url


class LearnSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")
    searxng_url: str | None = None
    public_url: str | None = None
    learn_search_provider: Literal["searxng", "fake"] = "searxng"
    learn_fake_results: str = "[]"
    learn_fetch_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    watches: bool = True
    gaps: bool = True
    guides: bool = True
    overview: bool = True
    quality: bool = True
    digest: bool = True
    notifications: bool = True
    daily_at: str = "07:00"
    timezone: str = "UTC"
    language: Literal["en", "zh-Hant"] = "zh-Hant"
    model_profile: str | None = Field(default=None, max_length=100)
    model_calls: int = Field(default=40, ge=0, le=1000)
    model_tokens: int = Field(default=100000, ge=0, le=10000000)
    pages_fetched: int = Field(default=100, ge=0, le=10000)
    new_sources: int = Field(default=20, ge=0, le=1000)
    megabytes: float = Field(default=50, ge=0, le=1000)
    max_items: int = Field(default=50, ge=1, le=200)
    guide_tokens: int = Field(default=24000, ge=100, le=200000)
    overview_changes: int = Field(default=3, ge=1, le=200)
    inbox_days: int = Field(default=30, ge=1, le=365)
    retention_days: int = Field(default=30, ge=1, le=3650)
    quality_k: int = Field(default=5, ge=1, le=100)
    quality_questions: int = Field(default=30, ge=1, le=200)
    quality_drop: float = Field(default=0.2, gt=0, le=1)
    gap_similarity: float = Field(default=0.88, ge=0, le=1)

    @model_validator(mode="after")
    def schedule_valid(self) -> "Policy":
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Use an IANA time zone, such as Asia/Taipei") from exc
        ScheduleSpec(daily_at=self.daily_at, timezone=self.timezone)
        return self

    def limits(self) -> dict[str, int]:
        return {
            "model_calls": self.model_calls,
            "model_tokens": self.model_tokens,
            "pages_fetched": self.pages_fetched,
            "new_sources": self.new_sources,
            "bytes": int(self.megabytes * 1024 * 1024),
        }


class WatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["url", "feed", "query", "sitemap", "sources"]
    target: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=300)
    enabled: bool = True
    interval_hours: int = Field(default=24, ge=1, le=8760)
    auto_accept: bool = False
    relevance_threshold: float = Field(default=0.84, ge=0, le=1)
    daily_cap: int = Field(default=5, ge=0, le=100)
    url_prefix: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def target_valid(self) -> "WatchInput":
        if self.kind in {"url", "feed", "sitemap"}:
            self.target = canonical_url(self.target)
        elif self.kind == "query" and not self.target.strip():
            raise ValueError("A search query is required")
        if self.url_prefix:
            self.url_prefix = canonical_url(self.url_prefix)
        return self


class RunInput(RequestBody):
    dry_run: bool = False
    force_digest: bool = False
    watch_id: str | None = None
    embedding_set_id: str | None = None
