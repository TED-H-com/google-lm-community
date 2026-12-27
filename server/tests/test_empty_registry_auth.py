"""An empty registry must reject an unknown credential without waiting on no targets."""

import asyncio
import secrets
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from glm.api.app import create_app
from glm.auth.grants import verify_secret_across
from glm.config import Settings


async def test_empty_registry_rejects_unknown_credential_without_waiting_on_empty_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_file = tmp_path / "databases.toml"
    database_file.write_text("# Empty registry\n")
    monkeypatch.setenv("GLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(database_file))
    monkeypatch.setenv("GLM_MODELS_FILE", str(tmp_path / "models.toml"))
    monkeypatch.delenv("GLM_SESSION_SECRET", raising=False)
    settings = Settings(
        databases_file=database_file,
        owner_token=SecretStr(secrets.token_urlsafe(32)),
        auth_disabled=False,
    )
    app = create_app(settings)
    unknown = secrets.token_urlsafe(48)
    original_wait = asyncio.wait
    empty_wait = False

    async def observe_wait(tasks, *args, **kwargs):
        nonlocal empty_wait
        if not tasks:
            empty_wait = True
        return await original_wait(tasks, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", observe_wait)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        ) as client:
            login = await client.post(
                "/api/v1/session", headers={"X-GLM-Request": "1"}, json={"token": unknown}
            )
            listing = await client.get(
                "/api/v1/me/notebooks", headers={"Authorization": f"Bearer {unknown}"}
            )
        assert (login.status_code, listing.status_code) == (401, 401)
        survey = await verify_secret_across(app.state.registry, unknown)
        assert not survey.grants and survey.unchecked == 0
        assert not empty_wait
    finally:
        await app.state.token_usage.close()
        await app.state.registry.close()
