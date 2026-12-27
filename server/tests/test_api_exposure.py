"""What a caller without valid credentials can learn from the server: nothing about notebooks."""

import base64
import logging

import httpx
import oracledb
import pytest
from conftest import Sandbox
from oracledb import errors
from pydantic import SecretStr

from glm.api.app import create_app

OWNER = {"Authorization": "Bearer owner-test-token"}
BOGUS = {"Authorization": "Bearer not-a-token-anyone-issued"}


def client_for(db: Sandbox) -> httpx.AsyncClient:
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def unreachable(db: Sandbox) -> str:
    """Register a notebook whose address refuses connections; returns a marker of that address."""
    with db.path.open("a") as file:
        file.write(
            '\n[databases.offline]\ndsn="127.0.0.1:1/internal_service_name"\n'
            'user="INTERNAL_USER"\npassword="unused"\n'
        )
    return "internal_service_name"


async def test_unknown_and_known_notebooks_look_the_same_without_credentials(db: Sandbox) -> None:
    async with client_for(db) as client:
        for path in ("sources?limit=1", "threads", "notes", "jobs", "stats", "tokens", ""):
            answers = []
            for slug in ("test", "no-such-notebook"):
                for headers in ({}, BOGUS):
                    response = await client.get(
                        f"/api/v1/notebooks/{slug}/{path}".rstrip("/"), headers=headers
                    )
                    answers.append((response.status_code, response.json()["code"]))
            assert set(answers) == {(401, "unauthorized")}, (path, answers)
        # Writing is no different.
        for slug in ("test", "no-such-notebook"):
            response = await client.post(
                f"/api/v1/notebooks/{slug}/sources",
                json={"kind": "text", "text": "x"},
                headers=BOGUS,
            )
            assert response.status_code == 401, response.text
        # The owner is told plainly.
        missing = await client.get("/api/v1/notebooks/no-such-notebook/sources", headers=OWNER)
        assert missing.status_code == 404 and missing.json()["code"] == "notebook_not_found"


async def test_database_errors_are_not_described_to_unverified_callers(db: Sandbox) -> None:
    marker = unreachable(db)
    db.registry.settings.connect_timeout = 3
    async with client_for(db) as client:
        nothing = await client.get("/api/v1/notebooks/offline/sources")
        assert nothing.status_code == 401, nothing.text
        unverified = await client.get("/api/v1/notebooks/offline/sources", headers=BOGUS)
        assert unverified.status_code == 401, unverified.text
        for text in (unverified.text, nothing.text):
            assert marker not in text and "127.0.0.1" not in text and "INTERNAL_USER" not in text
            assert "DPY-" not in text and "ORA-" not in text
        owner = await client.get("/api/v1/notebooks/offline/sources", headers=OWNER)
        assert owner.status_code == 503 and owner.json()["code"] == "database_unreachable"
        assert owner.json()["detail"]  # the owner is told what the probe saw


async def test_schema_and_interactive_documentation_need_credentials(db: Sandbox) -> None:
    async with client_for(db) as client:
        for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
            response = await client.get(path)
            assert "openapi" not in response.text.lower(), path
            assert "swagger" not in response.text.lower(), path
        assert (await client.get("/api/v1/openapi.json")).status_code == 401
        assert (await client.get("/api/v1/openapi.json", headers=BOGUS)).status_code == 401
        schema = await client.get("/api/v1/openapi.json", headers=OWNER)
        assert schema.status_code == 200
        assert "/api/v1/notebooks/{nb}" in schema.json()["paths"]
        assert schema.headers["cache-control"] == "no-store"


async def test_database_and_value_errors_do_not_return_exception_text(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "SYNTHETIC_DRIVER_TEXT"
    value_marker = "SYNTHETIC_VALUE_TEXT"
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)

    @app.get("/api/v1/synthetic-database-error")
    async def synthetic_database_error() -> None:
        raise oracledb.DatabaseError(marker)

    @app.get("/api/v1/synthetic-value-error")
    async def synthetic_value_error() -> None:
        raise ValueError(value_marker)

    app.router.routes.insert(0, app.router.routes.pop())
    app.router.routes.insert(0, app.router.routes.pop())

    driver = oracledb.DatabaseError(
        errors._Error(message=f"{marker} at secret.example", code=12541)
    )

    class Broken:
        async def __aenter__(self) -> None:
            raise driver

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(db.registry, "connection", lambda _slug: Broken())
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        owner = await client.get("/api/v1/synthetic-database-error", headers=OWNER)
        invalid = await client.get("/api/v1/synthetic-value-error", headers=OWNER)
    assert owner.status_code == 503 and owner.json()["code"] == "database_error"
    assert marker not in owner.text
    assert "DatabaseError" in owner.json()["detail"]
    assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_value"
    assert value_marker not in invalid.text
    info = await db.registry.probe("test", force=True)
    assert info.state == "unreachable"
    assert info.error is not None
    assert marker not in info.error
    assert "DatabaseError" in info.error and "ORA-12541" in info.error
    assert marker in caplog.text and value_marker in caplog.text


async def test_joplin_gateway_asks_for_credentials_before_anything_else(db: Sandbox) -> None:
    basic = {"Authorization": "Basic " + base64.b64encode(b"nobody:nothing").decode()}
    async with client_for(db) as client:
        without = [
            await client.request("PROPFIND", f"/dav/{slug}/") for slug in ("test", "no-such")
        ]
        assert {r.status_code for r in without} == {401}
        assert len({r.text for r in without}) == 1
        assert all("basic" in r.headers.get("www-authenticate", "").lower() for r in without)
        wrong = [
            await client.request("PROPFIND", f"/dav/{slug}/", headers=basic)
            for slug in ("test", "no-such")
        ]
        assert len({(r.status_code, r.text) for r in wrong}) == 1, [
            (r.status_code, r.text) for r in wrong
        ]
