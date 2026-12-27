"""Studio inherits credential-first REST checks and keeps feed failures opaque."""

import pytest
from conftest import Sandbox
from test_api_exposure import client_for, unreachable

from glm.db.sql import execute, transaction
from glm.dto import TokenCreate
from glm.store import studio, tokens


@pytest.mark.parametrize("state", ["unknown", "ready", "needs_migration", "unreachable"])
async def test_studio_credential_and_feed_matrix(db: Sandbox, state: str) -> None:
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="studio", scopes=["read"]))
        secret = await studio.feed_secret(conn, create_if_missing=True)
        assert secret
    if state == "needs_migration":
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update schema_migrations set checksum='unapplied'")
        db.registry.invalidate(db.slug)
    if state == "unreachable":
        unreachable(db)
    slug = {"unknown": "missing", "unreachable": "offline"}.get(state, db.slug)
    async with client_for(db) as client:
        canonical = await client.get("/api/v1/notebooks/missing/artifacts")
        feed_error = await client.get("/api/v1/notebooks/missing/artifacts/feed.xml")
        for credential in (None, "x" * 64, token.token):
            headers = {"Authorization": f"Bearer {credential}"} if credential else {}
            for path in ("", "/kinds", "/schedules", "/missing/audio"):
                response = await client.get(
                    f"/api/v1/notebooks/{slug}/artifacts{path}", headers=headers
                )
                if state != "ready" or credential != token.token:
                    assert response.status_code == 401
                    assert response.content == canonical.content
                    assert response.headers == canonical.headers
                else:
                    assert response.status_code == (404 if path.endswith("/audio") else 200)
        for capability in ("", "x" * 64, secret):
            if state == "ready" and capability == secret:
                continue
            for method in ("GET", "HEAD"):
                for path in ("/feed.xml", "/feed/missing/audio"):
                    response = await client.request(
                        method,
                        f"/api/v1/notebooks/{slug}/artifacts{path}",
                        params={"token": capability},
                    )
                    assert response.status_code == 404
                    if method == "GET":
                        assert response.content == feed_error.content


async def test_studio_failed_token_lookups_hide_database_errors(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="studio-race", scopes=["read"]))
        secret = await studio.feed_secret(conn, create_if_missing=True)
        assert secret
    assert (await db.registry.probe(db.slug)).state == "ready"
    async with client_for(db) as client:
        canonical = await client.get(f"/api/v1/notebooks/{db.slug}/artifacts")
        feed_error = await client.get(f"/api/v1/notebooks/{db.slug}/artifacts/feed.xml")
        for table, saved, paths, credential in (
            ("access_tokens", "studio_test_tokens", ("", "/kinds", "/missing/audio"), token.token),
            ("studio_feed", "studio_test_feed", ("/feed.xml", "/feed/missing/audio"), secret),
        ):
            async with db.connection() as conn:
                await execute(conn, f"alter table {table} rename to {saved}")
            try:
                for path in paths:
                    response = await client.get(
                        f"/api/v1/notebooks/{db.slug}/artifacts{path}",
                        headers={"Authorization": f"Bearer {credential}"},
                        params={"token": credential},
                    )
                    expected = canonical if table == "access_tokens" else feed_error
                    assert response.status_code == expected.status_code
                    assert response.content == expected.content
            finally:
                async with db.connection() as conn:
                    await execute(conn, f"alter table {saved} rename to {table}")
