"""Small async facade over the optional synchronous OCI SDK.

Only explicit fields leave this boundary. SDK exception text can contain request data,
so errors use selected service fields and redact known passwords before display.
HTTP retries are disabled:
the orchestrator reconciles by tag and uses a stable create retry token before retrying a mutation.
"""

import asyncio
import configparser
import importlib
import threading
from collections.abc import Callable
from typing import Any, Protocol, cast

from glm.cloud.errors import detail
from glm.cloud.models import CloudDatabase, CloudError, ProfileInfo, require_owned
from glm.cloud.settings import FREE_26AI_REGIONS, REGIONS_CHECKED, CloudSettings

# Daemon threads with a hard concurrency bound: slow optional hints cannot delay CLI exit
# or leave an unbounded executor queue after cancellation. Each socket also has a timeout.
_io_slots = threading.BoundedSemaphore(8)


async def io_call[T](call: Callable[[], T]) -> T:
    if not _io_slots.acquire(blocking=False):
        raise CloudError("Cloud requests are busy; retry shortly", code="cloud_busy")
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def deliver(value: T | None, error: BaseException | None) -> None:
        if not future.done():
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(cast(T, value))

    def work() -> None:
        value, error = None, None
        try:
            value = call()
        except Exception as exc:
            error = exc
        finally:
            _io_slots.release()
        try:
            loop.call_soon_threadsafe(deliver, value, error)
        except RuntimeError:
            pass  # The caller's event loop closed after a bounded optional hint.

    threading.Thread(target=work, name="glm-oci", daemon=True).start()
    try:
        return await future
    except CloudError:
        raise
    except Exception as exc:
        # This runs in the caller's context, where its slug's secret scope is available.
        raise CloudError(detail(exc)) from None


def profile_names(settings: CloudSettings) -> list[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        loaded = parser.read(settings.oci_config_file.expanduser())
    except (configparser.Error, OSError):
        raise CloudError(
            "Cannot parse OCI config; check its format and permissions",
            code="cloud_config_invalid",
        ) from None
    if not loaded:
        raise CloudError(
            "OCI config not found; configure an API-key profile first",
            code="cloud_unavailable",
        )
    names = parser.sections()
    if parser.defaults().get("tenancy"):
        names.insert(0, "DEFAULT")
    return names


class CloudClient(Protocol):
    region: str

    async def profile(self) -> ProfileInfo: ...
    async def list_databases(self, *, all_compartments: bool = False) -> list[CloudDatabase]: ...
    async def get(self, database_id: str) -> CloudDatabase: ...
    async def create(self, request: dict[str, Any], retry_token: str) -> CloudDatabase: ...
    async def action(self, database_id: str, slug: str, action: str) -> None: ...
    async def wallet(self, database_id: str, slug: str, password: str) -> bytes: ...
    async def terminate(self, database_id: str, slug: str, confirm_name: str) -> None: ...


class OCIClient:
    def __init__(self, profile: str, settings: CloudSettings, region: str | None = None) -> None:
        try:
            self.sdk: Any = importlib.import_module("oci")
        except ImportError:
            raise CloudError(
                "Install cloud support: uv sync --extra cloud (or pip install google-lm[cloud])",
                code="cloud_sdk_missing",
            ) from None
        self.name, self.settings = profile, settings
        self.config = self.sdk.config.from_file(str(settings.oci_config_file.expanduser()), profile)
        # OCI HTTP tracing can include request bodies containing credentials.
        self.config["log_requests"] = False
        self.region = region or self.config["region"]
        self.config["region"] = self.region
        self.options = {
            "timeout": (settings.cloud_http_timeout, settings.cloud_http_timeout),
            "retry_strategy": self.sdk.retry.NoneRetryStrategy(),
        }
        self.identity = self.sdk.identity.IdentityClient(self.config, **self.options)
        self.db = self.sdk.database.DatabaseClient(self.config, **self.options)

    def _all(self, function: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return self.sdk.pagination.list_call_get_all_results(function, *args, **kwargs).data

    def _database(self, value: Any, etag: str | None = None) -> CloudDatabase:
        result = CloudDatabase(
            id=value.id,
            compartment_id=value.compartment_id,
            display_name=value.display_name,
            db_name=value.db_name,
            db_version=value.db_version,
            lifecycle_state=value.lifecycle_state,
            is_free_tier=bool(value.is_free_tier),
            tags=value.freeform_tags or {},
            etag=etag,
            stops_at=value.time_reclamation_of_free_autonomous_database,
            deletes_at=value.time_deletion_of_free_autonomous_database,
            maintenance_begin=value.time_maintenance_begin,
            maintenance_end=value.time_maintenance_end,
            profile=self.name,
            region=self.region,
        )
        result.describe()
        return result

    async def profile(self) -> ProfileInfo:
        def read() -> ProfileInfo:
            tenancy_id = self.config["tenancy"]
            tenancy = self.identity.get_tenancy(tenancy_id).data
            regions = self._all(self.identity.list_region_subscriptions, tenancy_id)
            home = next(r.region_name for r in regions if r.is_home_region)
            self.region = home
            self.config["region"] = home
            self.db = self.sdk.database.DatabaseClient(self.config, **self.options)
            try:
                versions = self._all(
                    self.db.list_autonomous_db_versions,
                    tenancy_id,
                    db_workload="OLTP",
                )
                eligible = any(v.version == "26ai" and v.is_free_tier_enabled for v in versions)
                source = "service: list_autonomous_db_versions / is_free_tier_enabled"
            except Exception:
                eligible = home in FREE_26AI_REGIONS
                source = f"fallback region list checked {REGIONS_CHECKED}; version API unavailable"
            limits = self.sdk.limits.LimitsClient(self.config, **self.options)
            used = available = None
            try:
                value = limits.get_resource_availability(
                    "database", "adb-free-count", tenancy_id
                ).data
                used, available = int(value.used), int(value.available)
            except Exception:
                pass  # Unknown is explicit; create fails closed when a slot cannot be verified.
            return ProfileInfo(
                profile=self.name,
                tenancy_id=tenancy_id,
                tenancy_name=tenancy.name,
                home_region=home,
                eligible_26ai=eligible,
                eligibility_source=source,
                free_used=used,
                free_available=available,
                free_limit=(used + available)
                if (used is not None and available is not None)
                else None,
            )

        return await io_call(read)

    async def list_databases(self, *, all_compartments: bool = False) -> list[CloudDatabase]:
        def read() -> list[CloudDatabase]:
            root = self.config["tenancy"]
            compartments = [root]
            if all_compartments:
                compartments += [
                    c.id
                    for c in self._all(
                        self.identity.list_compartments,
                        root,
                        compartment_id_in_subtree=True,
                        access_level="ACCESSIBLE",
                        lifecycle_state="ACTIVE",
                    )
                ]
            return [
                self._database(db)
                for compartment in compartments
                for db in self._all(self.db.list_autonomous_databases, compartment)
                if db.lifecycle_state != "TERMINATED"
            ]

        return await io_call(read)

    async def get(self, database_id: str) -> CloudDatabase:
        def read() -> CloudDatabase:
            response = self.db.get_autonomous_database(database_id)
            return self._database(response.data, response.headers.get("etag"))

        return await io_call(read)

    def _allow_mutation(self) -> None:
        if self.settings.cloud_read_only:
            raise CloudError("Cloud mutations disabled by GLM_CLOUD_READ_ONLY")

    async def create(self, request: dict[str, Any], retry_token: str) -> CloudDatabase:
        self._allow_mutation()

        def write() -> CloudDatabase:
            response = self.db.create_autonomous_database(
                self.sdk.database.models.CreateAutonomousDatabaseDetails(**request),
                opc_retry_token=retry_token,
            )
            return self._database(response.data, response.headers.get("etag"))

        return await io_call(write)

    async def action(self, database_id: str, slug: str, action: str) -> None:
        if action not in {"start", "stop"}:
            raise CloudError("Unsupported lifecycle action")
        current = await self.get(database_id)
        require_owned(current, slug)
        self._allow_mutation()
        method = getattr(self.db, f"{action}_autonomous_database")
        await io_call(lambda: method(database_id, if_match=current.etag))

    async def wallet(self, database_id: str, slug: str, password: str) -> bytes:
        current = await self.get(database_id)
        require_owned(current, slug)

        self._allow_mutation()

        def download() -> bytes:
            response = self.db.generate_autonomous_database_wallet(
                database_id,
                self.sdk.database.models.GenerateAutonomousDatabaseWalletDetails(
                    password=password, generate_type="SINGLE"
                ),
            )
            stream = response.data
            try:
                # The service answers with Content-Encoding: gzip (seen live 2026-11-10), so the
                # raw bytes are not the zip: iterate the stream to its end with decoding on.
                parts: list[bytes] = []
                size = 0
                for part in stream.raw.stream(1024 * 1024, decode_content=True):
                    size += len(part)
                    if size > 16 * 1024 * 1024:
                        raise CloudError("Wallet archive exceeds 16 MiB")
                    parts.append(part)
                data = b"".join(parts)
                if not data.startswith(b"PK\x03\x04"):
                    raise CloudError("Wallet download is not a zip archive")
                return data
            finally:
                stream.close()

        return await io_call(download)

    async def terminate(self, database_id: str, slug: str, confirm_name: str) -> None:
        current = await self.get(database_id)
        require_owned(current, slug)
        if current.db_name != confirm_name:
            raise CloudError("Database name confirmation does not match exactly")
        self._allow_mutation()
        await io_call(
            lambda: self.db.delete_autonomous_database(database_id, if_match=current.etag)
        )


async def connect(profile: str, settings: CloudSettings, region: str | None = None) -> CloudClient:
    return await io_call(lambda: OCIClient(profile, settings, region))
