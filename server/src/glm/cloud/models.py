"""Safe, explicit output shapes: no SDK objects or credentials reach a response."""

import math
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

PUBLIC_CLOUD_FAILURE = (
    "Cloud operation failed; check the server log. / 雲端作業失敗，請查看伺服器日誌。"
)


class CloudError(RuntimeError):
    """A message that is safe to show without exposing SDK request bodies."""

    def __init__(self, message: str, *, code: str = "cloud_query_failed") -> None:
        super().__init__(message)
        self.code = code


class PaidStartRefused(CloudError):
    """An owner action is required. The message must contain only application text."""


class CloudConnection(BaseModel):
    profile: str
    region: str
    database_id: str
    compartment_id: str
    autostart: bool | None = None


class ProfileInfo(BaseModel):
    profile: str
    tenancy_id: str = ""
    tenancy_name: str = ""
    home_region: str = ""
    eligible_26ai: bool = False
    eligibility_source: str = ""
    free_used: int | None = None
    free_available: int | None = None
    free_limit: int | None = None
    error: str | None = None
    error_code: str | None = None


class CloudDatabase(BaseModel):
    id: str
    compartment_id: str
    display_name: str
    db_name: str
    db_version: str
    lifecycle_state: str
    is_free_tier: bool
    tags: dict[str, str] = Field(default_factory=dict)
    etag: str | None = None
    stops_at: datetime | None = None
    deletes_at: datetime | None = None
    maintenance_begin: datetime | None = None
    maintenance_end: datetime | None = None
    profile: str = ""
    region: str = ""
    registered_slug: str | None = None
    storage_used_bytes: int | None = None
    storage_error: str | None = None
    storage_error_code: Literal["unregistered", "not_available", "unavailable"] | None = None
    stop_reason: Literal["manual", "idle"] | None = None
    notices: list[str] = Field(default_factory=list)

    def describe(
        self, slug: str | None = None, now: datetime | None = None, *, autostart: bool | None = None
    ) -> None:
        now = now or datetime.now(UTC)
        self.notices = []
        self.stop_reason = None
        if self.stops_at:
            days = max(0, math.ceil((self.stops_at - now).total_seconds() / 86400))
            self.notices.append(f"Stops in {days} days unless there is database activity")
        if self.deletes_at:
            self.notices.append(f"Will be deleted on {self.deletes_at.isoformat()} unless started")
        if self.lifecycle_state == "STOPPED" and slug:
            self.stop_reason = "manual" if autostart is False else "idle"
            reason = (
                "Stopped with glm cloud stop"
                if autostart is False
                else "Database stopped (possibly by Oracle after inactivity)"
            )
            self.notices.append(f"{reason}; run glm cloud start {slug}")


def require_owned(database: CloudDatabase, slug: str) -> None:
    if database.tags.get("google-lm-slug") != slug:
        raise CloudError(f"Refusing unowned database: requires google-lm-slug={slug}")
