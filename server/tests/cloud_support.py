"""Cloud state fake; notebook SQL still uses the real disposable Oracle schema."""

import gzip
import io
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox, admin_args

from glm.cloud.files import PrivateFiles
from glm.cloud.models import CloudDatabase, CloudError, ProfileInfo, require_owned
from glm.cloud.service import CloudService
from glm.cloud.settings import CloudSettings
from glm.config import Settings
from glm.db import lifecycle
from glm.db.registry import DatabaseConfig, DatabaseRegistry


def wallet_zip(extra: str | None = None) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("tnsnames.ora", "GLMTEST_tp = (DESCRIPTION=())")
        archive.writestr("ewallet.pem", "test-only wallet data")
        archive.writestr("README", "discard me")
        if extra:
            archive.writestr(extra, "unsafe")
    return stream.getvalue()


class GzipWalletStream:
    """Mirror urllib3's raw stream: HTTP gzip remains unless decoding is requested."""

    def __init__(self, data: bytes) -> None:
        self.encoded = gzip.compress(data)
        self.raw = self
        self.closed = False
        self.decoding: list[bool] = []

    def stream(self, size: int, *, decode_content: bool = False):
        self.decoding.append(decode_content)
        data = gzip.decompress(self.encoded) if decode_content else self.encoded
        for offset in range(0, len(data), size):
            yield data[offset : offset + size]

    def close(self) -> None:
        self.closed = True


class FakeCloud:
    region = "us-ashburn-1"

    def __init__(self) -> None:
        self.info = ProfileInfo(
            profile="test",
            tenancy_id="tenancy",
            tenancy_name="Test",
            home_region=self.region,
            eligible_26ai=True,
            free_used=0,
            free_available=2,
        )
        self.databases: dict[str, CloudDatabase] = {}
        self.mutations: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.retry_tokens: list[str] = []
        self.lost_create_response = False
        self.fail_start = False
        self.polls: dict[str, int] = {}

    async def profile(self) -> ProfileInfo:
        return self.info.model_copy()

    async def list_databases(self, *, all_compartments: bool = False) -> list[CloudDatabase]:
        return [
            value.model_copy(deep=True)
            for value in self.databases.values()
            if value.lifecycle_state != "TERMINATED"
        ]

    async def get(self, database_id: str) -> CloudDatabase:
        value = self.databases[database_id]
        self.polls[database_id] = self.polls.get(database_id, 0) + 1
        if self.polls[database_id] >= 2:
            value.lifecycle_state = {
                "PROVISIONING": "AVAILABLE",
                "STARTING": "AVAILABLE",
                "STOPPING": "STOPPED",
                "TERMINATING": "TERMINATED",
            }.get(value.lifecycle_state, value.lifecycle_state)
        return value.model_copy(deep=True)

    async def create(self, request: dict[str, Any], retry_token: str) -> CloudDatabase:
        self.requests.append(request.copy())
        self.retry_tokens.append(retry_token)
        self.mutations.append("create")
        value = CloudDatabase(
            id="db1",
            compartment_id=request["compartment_id"],
            display_name=request["display_name"],
            db_name=request["db_name"],
            db_version=request["db_version"],
            lifecycle_state="PROVISIONING",
            is_free_tier=True,
            tags=request["freeform_tags"],
            profile="test",
            region=self.region,
        )
        self.databases[value.id] = value
        if self.lost_create_response:
            self.lost_create_response = False
            raise CloudError("Create response lost")
        return value.model_copy(deep=True)

    async def action(self, database_id: str, slug: str, action: str) -> None:
        value = self.databases[database_id]
        require_owned(value, slug)
        self.mutations.append(action)
        if self.fail_start:
            raise CloudError("Start failed")
        value.lifecycle_state = "STARTING" if action == "start" else "STOPPING"
        self.polls[database_id] = 0

    async def wallet(self, database_id: str, slug: str, password: str) -> bytes:
        require_owned(self.databases[database_id], slug)
        self.mutations.append("wallet")
        return wallet_zip()

    async def terminate(self, database_id: str, slug: str, confirm_name: str) -> None:
        value = self.databases[database_id]
        require_owned(value, slug)
        assert confirm_name == value.db_name
        self.mutations.append("delete")
        value.lifecycle_state = "TERMINATING"
        self.polls[database_id] = 0


@dataclass
class Harness:
    service: CloudService
    api: FakeCloud
    files: PrivateFiles
    raw_db: Sandbox


@pytest.fixture
async def cloud(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Harness]:
    settings = CloudSettings(
        cloud_config_dir=tmp_path / "config",
        oci_config_file=tmp_path / "oci" / "config",
        cloud_poll_seconds=0.001,
        # Keep the production wait budget: real schema initialization exceeded 43 s
        # under concurrent pytest load. Only fake cloud polling needs speeding up.
    )
    settings.oci_config_file.parent.mkdir()
    settings.oci_config_file.write_text("[test]\ntenancy=tenancy\n")
    registry = DatabaseRegistry(Settings(databases_file=tmp_path / "cloud.toml", query_timeout=10))
    api = FakeCloud()

    async def factory(profile: str, settings: CloudSettings, region: str | None):
        return api

    original_args = DatabaseConfig.connect_args
    original_bootstrap = lifecycle.bootstrap

    def local_args(config: DatabaseConfig) -> dict[str, object]:
        if config.cloud:
            return original_args(raw_db.config)
        return original_args(config)

    async def local_bootstrap(config: DatabaseConfig, admin_user: str, admin_password: str) -> None:
        args = admin_args()
        await original_bootstrap(raw_db.config, args["user"], args["password"])

    monkeypatch.setattr(DatabaseConfig, "connect_args", local_args)
    monkeypatch.setattr(lifecycle, "bootstrap", local_bootstrap)
    service = CloudService(registry, settings, factory)
    try:
        yield Harness(service, api, PrivateFiles(settings.cloud_config_dir, "demo"), raw_db)
    finally:
        await registry.close()
