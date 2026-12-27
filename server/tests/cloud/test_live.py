"""Explicit opt-in; exclusively list/get OCI operations, never wallet generation."""

import os

import pytest

from glm.cloud.service import CloudService
from glm.cloud.settings import CloudSettings
from glm.db.registry import DatabaseRegistry


@pytest.mark.live
async def test_profiles_and_databases_read_only() -> None:
    registry = DatabaseRegistry()
    service = CloudService(registry, CloudSettings(cloud_read_only=True))
    try:
        profiles = await service.profiles()
        assert profiles and all(not profile.error for profile in profiles)
        assert all(profile.eligibility_source.startswith("service:") for profile in profiles)
        slug = os.environ["GLM_TEST_CLOUD_SLUG"]
        databases = await service.databases(os.getenv("GLM_TEST_CLOUD_PROFILE", "DEFAULT"))
        assert any(database.tags.get("google-lm-slug") == slug for database in databases)
    finally:
        await registry.close()
