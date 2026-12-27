"""Bounded listing hints and opt-in worker recovery; only ephemeral in-process state."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Literal

from glm.cloud import client
from glm.cloud.models import CloudError, require_owned
from glm.cloud.service import CloudService
from glm.cloud.settings import CloudSettings
from glm.db import cloud as cloud_store
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import Connection


class CloudHint(tuple[str, str]):
    stops_at: datetime | None = None
    deletes_at: datetime | None = None
    stop_reason: Literal["manual", "idle"] | None = None

    def __new__(
        cls,
        state: str,
        notice: str,
        *,
        stops_at: datetime | None = None,
        deletes_at: datetime | None = None,
        stop_reason: Literal["manual", "idle"] | None = None,
    ) -> "CloudHint":
        obj = super().__new__(cls, (state, notice))
        obj.stops_at = stops_at
        obj.deletes_at = deletes_at
        obj.stop_reason = stop_reason
        return obj


async def hint(slug: str, config: DatabaseConfig) -> CloudHint:
    settings = CloudSettings()
    assert config.cloud is not None
    try:
        async with asyncio.timeout(settings.cloud_hint_timeout):
            api = await client.connect(config.cloud.profile, settings, config.cloud.region)
            database = await api.get(config.cloud.database_id)
            database.describe(slug, autostart=config.cloud.autostart)
            return CloudHint(
                database.lifecycle_state,
                "; ".join(database.notices),
                stops_at=database.stops_at,
                deletes_at=database.deletes_at,
                stop_reason=database.stop_reason,
            )
    except Exception:
        return CloudHint("UNKNOWN", f"Cloud state unavailable; run glm cloud status {slug}")


class Autostart:
    def __init__(self, registry: DatabaseRegistry, service: CloudService | None = None) -> None:
        self.service = service or CloudService(registry)
        self.settings = self.service.settings
        self.next_attempt: dict[str, float] = {}
        self.due: dict[str, datetime | None] = {}

    async def observe(self, slug: str, conn: Connection) -> None:
        if self.settings.cloud_autostart:
            self.due[slug] = await cloud_store.next_due(conn)

    async def maybe_start(self, slug: str) -> bool:
        if not self.settings.cloud_autostart:
            return False
        config = (await self.service.registry.entries()).get(slug)
        if not config or not config.cloud or config.cloud.autostart is False:
            return False
        now = time.monotonic()
        if self.next_attempt.get(slug, 0) > now:
            return False
        due = self.due.get(slug)
        if slug in self.due and (due is None or due > datetime.now(UTC)):
            return False
        # Set before any await so failed/overlapping attempts cannot hammer the service.
        self.next_attempt[slug] = now + self.settings.cloud_autostart_interval
        log = logging.getLogger(__name__)
        try:
            _, database, _ = await self.service.registered(slug)
        except (CloudError, TimeoutError) as exc:
            log.warning(
                "Cloud autostart refused for %s: Always Free status is unknown (%s); "
                "retry is rate-limited",
                slug,
                exc,
            )
            return False
        try:
            require_owned(database, slug)
            if database.lifecycle_state in {"STOPPED", "STARTING"}:
                if not database.is_free_tier:
                    log.warning(
                        "Cloud autostart refused for %s: the provider reports this database "
                        "is not Always Free now; retry is rate-limited",
                        slug,
                    )
                    return False
                await self.service.change_state(slug, "start", automatic=True)
                return True
        except (CloudError, TimeoutError) as exc:
            log.warning("Cloud autostart failed for %s: %s; retry is rate-limited", slug, exc)
        return False
