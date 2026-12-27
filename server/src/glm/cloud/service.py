"""Resumable cloud creation and lifecycle orchestration using foundation DB operations."""

import asyncio
import hashlib
import importlib.util
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from glm.asyncio_tools import run_checks
from glm.cloud import client, errors
from glm.cloud.client import CloudClient
from glm.cloud.files import PrivateFiles, validate_slug
from glm.cloud.models import (
    PUBLIC_CLOUD_FAILURE,
    CloudConnection,
    CloudDatabase,
    CloudError,
    PaidStartRefused,
    ProfileInfo,
    require_owned,
)
from glm.cloud.settings import CloudSettings
from glm.db import lifecycle, registry_file
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.store import stats

ClientFactory = Callable[[str, CloudSettings, str | None], Awaitable[CloudClient]]
Progress = Callable[[str], None]


def database_name(tenancy: str, slug: str) -> str:
    readable = "".join(char for char in slug if char.isascii() and char.isalnum())[:14].upper()
    suffix = hashlib.sha256(f"{tenancy}\0{slug}".encode()).hexdigest()[:8].upper()
    return f"GLM{readable}{suffix}"


def request_shape(name: str, slug: str, compartment: str) -> dict[str, Any]:
    return {
        "compartment_id": compartment,
        "display_name": f"google-lm-{slug}",
        "db_name": name,
        "admin_password": "<redacted: saved admin_password file>",
        "db_workload": "OLTP",
        "is_free_tier": True,
        "db_version": "26ai",
        "compute_model": "ECPU",
        "compute_count": 2,
        "data_storage_size_in_gbs": 20,
        "license_model": "LICENSE_INCLUDED",
        "is_mtls_connection_required": True,
        "freeform_tags": {"google-lm-slug": slug},
    }


class CloudService:
    def __init__(
        self,
        registry: DatabaseRegistry,
        settings: CloudSettings | None = None,
        factory: ClientFactory | None = None,
        progress: Progress | None = None,
    ) -> None:
        self.registry = registry
        self.settings = settings or CloudSettings()
        self.factory = factory or client.connect
        self.progress = progress or (lambda message: None)

    async def profiles(
        self, profile: str | None = None, *, names_only: bool = False
    ) -> list[ProfileInfo]:
        names = [profile] if profile else client.profile_names(self.settings)
        if names_only:
            if self.factory is client.connect and importlib.util.find_spec("oci") is None:
                raise CloudError(
                    "Install cloud support: uv sync --extra cloud "
                    "(or pip install google-lm[cloud])",
                    code="cloud_sdk_missing",
                )
            return [ProfileInfo(profile=name) for name in names]

        async def read(name: str) -> ProfileInfo:
            try:
                api = await self.factory(name, self.settings, None)
                return await api.profile()
            except CloudError as exc:
                if exc.code == "cloud_sdk_missing":
                    raise
                logging.getLogger(__name__).warning("Cloud profile unavailable", exc_info=exc)
                return ProfileInfo(profile=name, error=PUBLIC_CLOUD_FAILURE, error_code=exc.code)

        # Sequential profiles avoid exhausting the bounded SDK pool in large config files.
        return [await read(name) for name in names]

    async def _storage(self, database: CloudDatabase, entries: dict[str, DatabaseConfig]) -> None:
        slug = next(
            (
                slug
                for slug, config in entries.items()
                if config.cloud and config.cloud.database_id == database.id
            ),
            None,
        )
        database.registered_slug = slug
        cloud = entries[slug].cloud if slug else None
        database.describe(slug, autostart=cloud.autostart if cloud else None)
        if slug is None:
            database.storage_error = (
                "Not registered; cloud API does not report free-tier storage use"
            )
            database.storage_error_code = "unregistered"
        elif database.lifecycle_state != "AVAILABLE":
            database.storage_error = "Database is not available; SQL storage statistics unavailable"
            database.storage_error_code = "not_available"
        else:
            try:
                async with asyncio.timeout(
                    self.registry.settings.connect_timeout + self.registry.settings.query_timeout
                ):
                    async with self.registry.connection(slug) as conn:
                        database.storage_used_bytes = (
                            await stats.get(conn, entries[slug].quota_gb)
                        ).total_bytes
                        database.storage_error = None
                        database.storage_error_code = None
            except Exception:
                database.storage_error = "SQL storage statistics unavailable"
                database.storage_error_code = "unavailable"

    async def databases(
        self, profile: str | None = None, all_compartments: bool = False
    ) -> list[CloudDatabase]:
        entries = await self.registry.entries()
        result: list[CloudDatabase] = []
        for name in [profile] if profile else client.profile_names(self.settings):
            api = await self.factory(name, self.settings, None)
            await api.profile()  # Always Free resources are in the tenancy's home region.
            found = await api.list_databases(all_compartments=all_compartments)
            await run_checks(self._storage(database, entries) for database in found)
            result.extend(found)
        return result

    async def registered(self, slug: str) -> tuple[CloudClient, CloudDatabase, DatabaseConfig]:
        config = (await self.registry.entries()).get(slug)
        if config is None:
            raise KeyError(slug)
        if config.cloud is None:
            raise CloudError(f"{slug} is not a registered cloud notebook")
        cloud = config.cloud
        api = await self.factory(cloud.profile, self.settings, cloud.region)
        database = await api.get(cloud.database_id)
        if database.compartment_id != cloud.compartment_id:
            raise CloudError("Database compartment differs from the registry; reconcile it first")
        return api, database, config

    async def status(self, slug: str | None = None) -> list[CloudDatabase]:
        entries = await self.registry.entries()
        names = [slug] if slug else [key for key, value in entries.items() if value.cloud]
        result = []
        for name in names:
            _, database, _ = await self.registered(name)
            await self._storage(database, entries)
            result.append(database)
        return result

    async def wait(
        self, api: CloudClient, database: CloudDatabase, slug: str, target: str
    ) -> CloudDatabase:
        async with asyncio.timeout(self.settings.cloud_wait_timeout):
            while True:
                require_owned(database, slug)
                self.progress(f"{slug}: {database.lifecycle_state}")
                if database.lifecycle_state == target:
                    return database
                if database.lifecycle_state in {
                    "UNAVAILABLE",
                    "INACCESSIBLE",
                    "TERMINATED",
                    "TERMINATING",
                    "FAILED",
                }:
                    if target != "TERMINATED":
                        raise CloudError(
                            f"Database entered {database.lifecycle_state}; "
                            "inspect its OCI status before retrying"
                        )
                await asyncio.sleep(self.settings.cloud_poll_seconds)
                database = await api.get(database.id)

    def _autostart(self, slug: str, config: DatabaseConfig, value: bool | None) -> DatabaseConfig:
        assert config.cloud is not None
        updated = config.model_copy(
            update={"cloud": config.cloud.model_copy(update={"autostart": value})}
        )
        registry_file.update(self.registry.settings.databases_file, slug, updated, expected=config)
        self.registry.invalidate(slug)
        return updated

    async def change_state(
        self, slug: str, action: str, *, automatic: bool = False, allow_paid: bool = False
    ) -> CloudDatabase:
        if slug not in await self.registry.entries():
            raise KeyError(slug)
        files = PrivateFiles(self.settings.cloud_config_dir, slug)
        with errors.operation_errors(files), files.lock():
            api, database, config = await self.registered(slug)
            require_owned(database, slug)
            target, transit, initial = (
                ("AVAILABLE", "STARTING", "STOPPED")
                if action == "start"
                else ("STOPPED", "STOPPING", "AVAILABLE")
            )
            if action not in {"start", "stop"}:
                raise CloudError("Unsupported lifecycle action")
            if database.lifecycle_state not in {target, transit, initial}:
                raise CloudError(f"Cannot {action} a database in {database.lifecycle_state}")
            assert config.cloud is not None
            if automatic and config.cloud.autostart is False:
                raise CloudError(f"Stopped with glm cloud stop; run glm cloud start {slug}")
            if action == "start" and not database.is_free_tier:
                if automatic:
                    raise CloudError("Database is not Always Free; refusing automatic start")
                if not allow_paid:
                    raise PaidStartRefused(
                        "Database is not Always Free; "
                        "pass --allow-paid or allow_paid=true to start it"
                        " / 資料庫不屬於 Always Free；"
                        "若要啟動，請加上 --allow-paid 或設定 allow_paid=true"
                    )
            if action == "stop":
                config = self._autostart(slug, config, False)
            # Invalidate even after an ambiguous response or a failed wait.
            self.registry.invalidate(slug)
            if database.lifecycle_state == initial:
                await api.action(database.id, slug, action)
                database = await api.get(database.id)
            database = await self.wait(api, database, slug, target)
            if action == "start":
                self._autostart(slug, config, None)
            self.registry.invalidate(slug)
            return database

    async def wallet(self, slug: str) -> dict[str, str]:
        files = PrivateFiles(self.settings.cloud_config_dir, slug)
        with errors.operation_errors(files), files.lock():
            api, database, config = await self.registered(slug)
            require_owned(database, slug)
            if config.wallet_dir != str(files.wallet) or config.wallet_password_file != str(
                files.secrets / "wallet_password"
            ):
                raise CloudError("Wallet refresh requires the managed credential layout")
            files.ensure_secrets(existing_database=True, refresh_wallet=True)
            data = await api.wallet(database.id, slug, files.read_secret("wallet_password"))
            files.install_wallet(data)
            # Existing sessions remain usable; future physical sessions use the replaced wallet.
            self.registry.invalidate(slug)
            return {"slug": slug, "wallet_dir": str(files.wallet)}

    async def create(
        self,
        slug: str,
        profile: str,
        *,
        title: str | None = None,
        embedding: str = "oracle_onnx",
        compartment: str | None = None,
        service: str = "tp",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        validate_slug(slug)
        if embedding not in {"oracle_onnx", "fake"}:
            raise CloudError("Embedding must be oracle_onnx or fake")
        if service not in {"tp", "tpurgent", "low", "medium", "high"}:
            raise CloudError("Unknown Autonomous service alias")
        if not 1 <= len(title or slug) <= 400:
            raise CloudError("Title must contain 1..400 characters")
        timings: dict[str, float] = {}
        step = "preflight"

        @asynccontextmanager
        async def measure(name: str) -> AsyncIterator[None]:
            nonlocal step
            step = name
            self.progress(f"{name} …")
            began = time.monotonic()
            yield
            timings[name] = round(time.monotonic() - began, 3)
            self.progress(f"{name}: done ({timings[name]:.3f}s)")

        files = PrivateFiles(self.settings.cloud_config_dir, slug)
        # Dry-run performs no local writes, including locks or credentials.
        try:
            with errors.secret_scope(files):
                if dry_run:
                    return await self._preflight(slug, profile, compartment, service, dry_run=True)
                with files.lock():
                    async with measure("preflight"):
                        plan = await self._preflight(slug, profile, compartment, service)
                        api: CloudClient = plan.pop("api")
                        database: CloudDatabase | None = plan.pop("database")
                        expected: DatabaseConfig | None = plan.pop("expected")
                        request = plan["request"]
                    async with measure("credentials"):
                        files.ensure_secrets(existing_database=database is not None)
                    async with measure("provision"):
                        if database is None:
                            request = dict(
                                request, admin_password=files.read_secret("admin_password")
                            )
                            # Stable across retries; OCI expires tokens after 24h.
                            retry = hashlib.sha256(
                                (
                                    plan["tenancy_id"] + slug + files.read_secret("admin_password")
                                ).encode()
                            ).hexdigest()
                            database = await api.create(request, retry)
                        require_owned(database, slug)
                        if database.lifecycle_state == "STOPPED":
                            await api.action(database.id, slug, "start")
                            database = await api.get(database.id)
                        database = await self.wait(api, database, slug, "AVAILABLE")
                    async with measure("wallet"):
                        if not files.wallet_ready():
                            data = await api.wallet(
                                database.id, slug, files.read_secret("wallet_password")
                            )
                            files.install_wallet(data)
                    async with measure("register"):
                        config = DatabaseConfig(
                            dsn=f"{database.db_name.lower()}_{service}",
                            user="GLMAPP",
                            password_file=str(files.secrets / "app_password"),
                            wallet_dir=str(files.wallet),
                            wallet_password_file=str(files.secrets / "wallet_password"),
                            cloud=CloudConnection(
                                profile=profile,
                                region=api.region,
                                database_id=database.id,
                                compartment_id=database.compartment_id,
                                autostart=expected.cloud.autostart
                                if expected and expected.cloud
                                else None,
                            ),
                        )
                        if expected and expected != config:
                            raise CloudError(
                                "Existing registry connection differs from the managed layout; "
                                "reconcile it before resuming"
                            )
                        registry_file.update(
                            self.registry.settings.databases_file, slug, config, expected=expected
                        )
                    async with measure("bootstrap"):
                        async with asyncio.timeout(self.settings.cloud_wait_timeout):
                            await lifecycle.bootstrap(
                                config, "ADMIN", files.read_secret("admin_password")
                            )
                    async with measure("initialize"):
                        async with asyncio.timeout(self.settings.cloud_wait_timeout):
                            await lifecycle.initialize(
                                self.registry, slug, title or slug, embedding
                            )
                    async with measure("check"):
                        async with self.registry.connection(slug) as conn:
                            diagnosis = await lifecycle.check(conn, self.registry.settings)
                        state = (await self.registry.probe(slug, force=True)).state
                        failed = [
                            name
                            for name, passed in diagnosis.checks.items()
                            if not passed and (name != "model_present" or embedding != "fake")
                        ]
                        if state != "ready" or failed:
                            raise CloudError(
                                f"Notebook state={state}; failed checks: {', '.join(failed)}"
                            )
                    return {
                        "slug": slug,
                        "database_name": database.db_name,
                        "region": api.region,
                        "state": state,
                        "check": diagnosis.model_dump(),
                        "seconds": timings,
                    }
        except Exception as exc:
            detail = errors.detail(exc, files.known_passwords())
            raise CloudError(
                f"Create failed at {step}: {detail}. Re-run the same command to continue."
            ) from None

    async def _preflight(
        self,
        slug: str,
        profile: str,
        compartment: str | None,
        service: str,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        api = await self.factory(profile, self.settings, None)
        info = await api.profile()
        expected = (await self.registry.entries()).get(slug)
        if expected and (
            not expected.cloud
            or expected.cloud.profile != profile
            or expected.cloud.region != info.home_region
        ):
            raise CloudError("Slug is already registered to another connection")
        # Include child compartments on resume so a tag cannot silently create a duplicate.
        databases = await api.list_databases(all_compartments=True)
        matches = [db for db in databases if db.tags.get("google-lm-slug") == slug]
        if len(matches) > 1:
            raise CloudError("Multiple databases have this slug tag; resolve the ambiguity first")
        database = matches[0] if matches else None
        if expected:
            assert expected.cloud is not None
            if not database or database.id != expected.cloud.database_id:
                raise CloudError(
                    "Registry and cloud tag disagree; refusing to create a replacement"
                )
        if database:
            if not database.is_free_tier or database.db_version != "26ai":
                raise CloudError("Existing tagged database is not an Always Free 26ai notebook")
            if compartment and database.compartment_id != compartment:
                raise CloudError("Existing tagged database is in another compartment")
        else:
            if not info.eligible_26ai:
                raise CloudError(f"Home region {info.home_region} cannot host Always Free 26ai")
            if info.free_available is None:
                raise CloudError("Cannot verify free slots; check access to the limits API")
            if info.free_available < 1:
                raise CloudError("No Always Free slot available (two per tenancy)")
        name = database.db_name if database else database_name(info.tenancy_id, slug)
        if any(db.db_name.upper() == name.upper() and db is not database for db in databases):
            raise CloudError(
                "Database name collision; refusing to modify or reuse an unrelated database"
            )
        request = request_shape(
            name, slug, database.compartment_id if database else compartment or info.tenancy_id
        )
        result: dict[str, Any] = {
            "slug": slug,
            "profile": profile,
            "region": info.home_region,
            "tenancy_id": info.tenancy_id,
            "resumed": database is not None,
            "request": request,
            "service": service,
            "plan": [
                "save private credentials",
                "create or resume tagged database",
                "wait for AVAILABLE",
                "fetch thin wallet if absent",
                "register",
                "bootstrap",
                "initialize",
                "check",
            ],
        }
        if not dry_run:
            result.update(api=api, database=database, expected=expected)
        return result
