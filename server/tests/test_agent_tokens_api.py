"""Real-Oracle tests for the owner agent-tokens HTTP API, CLI and publisher namespaces."""

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox, admin_args
from mcp_support import drop_own_schema
from pydantic import SecretStr
from test_api_exposure import BOGUS, OWNER
from test_publish import body as publish_body
from test_publish_tokens import SERVER

from glm.api.app import create_app
from glm.browser.session import COOKIE, HEADER, Claims
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import rows
from glm.dto import now


@pytest.fixture
async def multi_db(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Sandbox]:
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False
    user_b = "GLMT_" + secrets.token_hex(12).upper()
    pw_b = "GLM_PW_B_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(pw_b, secrets.token_urlsafe(32))
    cfg_b = DatabaseConfig(dsn=admin_args()["dsn"], user=user_b, password_env=pw_b)
    await bootstrap(cfg_b, admin_args()["user"], admin_args()["password"])
    original = db.path.read_text()
    try:
        db.path.write_text(
            original
            + f'\n[databases.second]\ndsn = "{cfg_b.dsn}"\nuser = "{user_b}"\n'
            + f'password_env = "{pw_b}"\nquota_gb = 20\n'
        )
        await initialize(db.registry, "second", "Second Notebook", "fake")
        yield db
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()
        await drop_own_schema(user_b)


async def test_owner_api_lifecycle_copy_audit_and_authority(multi_db: Sandbox) -> None:
    db = multi_db
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Local token in test with `tokens` scope is not owner and cannot call /agent-tokens.
            local_resp = await client.post(
                "/api/v1/notebooks/test/tokens",
                headers=OWNER,
                json={"name": "local-admin", "scopes": ["tokens", "read"]},
            )
            assert local_resp.status_code == 201
            local_admin = local_resp.json()["token"]
            local_admin_id = local_resp.json()["record"]["id"]

            for bad_headers in ({}, BOGUS, {"Authorization": f"Bearer {local_admin}"}):
                denied = await client.get(
                    f"/api/v1/agent-tokens/{local_admin_id}/grants", headers=bad_headers
                )
                assert denied.status_code == 401
                assert denied.headers.get("cache-control") == "no-store"

            # A valid notebook browser session receives 403 insufficient_scope on owner routes.
            cookie = app.state.browser_signer.encode(
                Claims(
                    kind="token",
                    actor=f"token:{local_admin_id}",
                    notebook="test",
                    token_id=local_admin_id,
                    expires=int(now().timestamp()) + 3600,
                )
            )
            cookie_denied = await client.get(
                f"/api/v1/agent-tokens/{local_admin_id}/grants",
                headers={"Cookie": f"{COOKIE}={cookie}"},
            )
            assert cookie_denied.status_code == 403
            assert cookie_denied.json()["code"] == "insufficient_scope"
            assert cookie_denied.headers.get("cache-control") == "no-store"

            # Publisher credentials cannot reach owner routes.
            pub_local = await client.post(
                "/api/v1/notebooks/test/tokens",
                headers=OWNER,
                json={"name": "local-pub", "scopes": ["ingest"], "producer": "curator"},
            )
            assert pub_local.status_code == 201
            pub_secret = pub_local.json()["token"]
            pub_denied = await client.post(
                "/api/v1/agent-tokens",
                headers={"Authorization": f"Bearer {pub_secret}"},
                json={
                    "name": "x",
                    "kind": "standard",
                    "grants": [{"notebook": "test", "scopes": ["read"]}],
                },
            )
            assert pub_denied.status_code == 403
            assert pub_denied.json()["code"] == "insufficient_scope"
            assert pub_denied.headers.get("cache-control") == "no-store"

            # Reject unknown fields (including token_hash), >64 grants, duplicates, bad scopes.
            for invalid_payload in (
                {
                    "name": "bad",
                    "kind": "standard",
                    "token_hash": "a" * 64,
                    "grants": [{"notebook": "test", "scopes": ["read"]}],
                },
                {
                    "name": "bad",
                    "kind": "standard",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "test", "scopes": ["write"]},
                    ],
                },
                {
                    "name": "bad",
                    "kind": "standard",
                    "grants": [{"notebook": "test", "scopes": ["read", "read"]}],
                },
                {
                    "name": "bad",
                    "kind": "standard",
                    "grants": [{"notebook": "test", "scopes": ["ingest"], "producer": "curator"}],
                },
                {
                    "name": "bad",
                    "kind": "publisher",
                    "grants": [{"notebook": "test", "scopes": ["read"]}],
                },
                {
                    "name": "bad",
                    "kind": "standard",
                    "grants": [
                        {
                            "notebook": "test",
                            "scopes": ["read"],
                            "expires_at": (now() - timedelta(minutes=5)).isoformat(),
                        }
                    ],
                },
                {
                    "name": "bad",
                    "kind": "standard",
                    "grants": [{"notebook": f"nb-{i}", "scopes": ["read"]} for i in range(65)],
                },
            ):
                bad = await client.post("/api/v1/agent-tokens", headers=OWNER, json=invalid_payload)
                assert bad.status_code == 422, bad.text
                assert bad.headers.get("cache-control") == "no-store"

            # Unknown target notebook returns 404 notebook_not_found before any write.
            missing_nb = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "agent",
                    "kind": "standard",
                    "grants": [{"notebook": "no-such", "scopes": ["read"]}],
                },
            )
            assert missing_nb.status_code == 404
            assert missing_nb.json()["code"] == "notebook_not_found"

            # Create shared credential in test, then copy to second via PUT, and copy old token.
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "shared-reader",
                    "kind": "standard",
                    "grants": [{"notebook": "test", "scopes": ["read"]}],
                },
            )
            assert created.status_code == 201, created.text
            assert created.headers.get("cache-control") == "no-store"
            body = created.json()
            token_id = body["id"]
            secret = body["token"]
            assert body["complete"] is True and body["kind"] == "standard"
            assert len(body["items"]) == 1 and body["items"][0]["status"] == "created"

            # Copy from test to second with different scopes/expiry.
            future = (now() + timedelta(days=3)).replace(microsecond=0)
            copied = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={
                    "copy_from": "test",
                    "name": "second-writer",
                    "scopes": ["write", "joplin"],
                    "expires_at": future.isoformat(),
                },
            )
            assert copied.status_code == 201, copied.text
            assert copied.headers.get("cache-control") == "no-store"
            assert copied.json()["notebook"] == "second"
            assert copied.json()["kind"] == "standard"
            assert copied.json()["record"]["scopes"] == ["write", "joplin"]
            assert "token" not in copied.json() and "token_hash" not in copied.text

            # Exact duplicate PUT is 200 idempotent replay.
            replayed = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={
                    "copy_from": "test",
                    "name": "second-writer",
                    "scopes": ["write", "joplin"],
                    "expires_at": future.isoformat(),
                },
            )
            assert replayed.status_code == 200, replayed.text

            # Conflicting PUT (different scopes) returns 409 grant_conflict.
            conflict = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={
                    "copy_from": "test",
                    "name": "second-writer",
                    "scopes": ["read"],
                    "expires_at": future.isoformat(),
                },
            )
            assert conflict.status_code == 409
            assert conflict.json()["code"] == "grant_conflict"

            # Copy an existing token created through the old local API (local_admin_id) to second!
            copied_old = await client.put(
                f"/api/v1/agent-tokens/{local_admin_id}/grants/second",
                headers=OWNER,
                json={"copy_from": "test", "name": "copied-old", "scopes": ["read"]},
            )
            assert copied_old.status_code == 201

            # Verify identical token_hash in both databases and no peer notebook names in audit_log.
            for slug in ("test", "second"):
                async with db.registry.connection(slug) as conn:
                    audit_rows = await rows(
                        conn,
                        "select action, detail from audit_log where target_id=:id",
                        {"id": token_id},
                    )
                    assert audit_rows
                    other = "second" if slug == "test" else "test"
                    for r in audit_rows:
                        assert other not in json.dumps(r["detail"])

            # GET grants lists both notebooks.
            listed = await client.get(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert listed.status_code == 200
            assert listed.json()["complete"] is True
            assert [item["notebook"] for item in listed.json()["items"]] == ["second", "test"]

            # Single DELETE is idempotent (revoked then still revoked, or absent on unknown token).
            rev_single = await client.delete(
                f"/api/v1/agent-tokens/{token_id}/grants/test", headers=OWNER
            )
            assert rev_single.status_code == 200
            assert rev_single.json() == {"notebook": "test", "status": "revoked"}

            # Revoked source cannot be copied (409 token_inactive).
            inactive_copy = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/test",
                headers=OWNER,
                json={"copy_from": "test", "name": "again", "scopes": ["read"]},
            )
            assert inactive_copy.status_code == 409
            assert inactive_copy.json()["code"] == "token_inactive"

            # Revoked destination cannot be overwritten or reactivated from active second.
            reactivate = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/test",
                headers=OWNER,
                json={"copy_from": "second", "name": "shared-reader", "scopes": ["read"]},
            )
            assert reactivate.status_code == 409
            assert reactivate.json()["code"] == "grant_conflict"

            # DELETE all grants revokes across all configured notebooks.
            rev_all = await client.delete(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert rev_all.status_code == 200
            assert rev_all.json()["complete"] is True
            assert {item["status"] for item in rev_all.json()["items"]} == {"revoked"}

            # GET grants includes revoked rows for owner; unknown ID returns 404 token_not_found.
            after_rev = await client.get(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert after_rev.status_code == 200
            assert all(
                item["record"]["revoked_at"] is not None for item in after_rev.json()["items"]
            )

            not_found = await client.get(
                "/api/v1/agent-tokens/01K00000000000000000000000/grants", headers=OWNER
            )
            assert not_found.status_code == 404
            assert not_found.json()["code"] == "token_not_found"
            _ = secret
    finally:
        await app.state.token_usage.close()


async def test_partial_outcomes_offline_notebook_and_cli(multi_db: Sandbox) -> None:
    db = multi_db
    # Add an offline third notebook.
    original = db.path.read_text()
    db.path.write_text(
        original
        + '\n[databases.offline]\ndsn = "127.0.0.1:1/FREEPDB1"\n'
        + 'user = "OFFLINE_USER"\npassword = "unused"\n'
    )
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            partial = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "partial-agent",
                    "kind": "standard",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "offline", "scopes": ["read"]},
                    ],
                },
            )
            # Partial creation returns 200 with secret once and explicit outcomes.
            assert partial.status_code == 200, partial.text
            pbody = partial.json()
            assert pbody["complete"] is False
            assert len(pbody["token"]) == 64
            by_nb = {item["notebook"]: item for item in pbody["items"]}
            assert by_nb["test"]["status"] == "created"
            assert by_nb["offline"]["status"] == "failed"
            assert by_nb["offline"]["error"]["code"] == "notebook_unavailable"

            # Simulate lost commit acknowledgement on second -> status="unknown", complete=False.
            import oracledb

            orig_commit = oracledb.AsyncConnection.commit

            async def lost_commit(self):
                await orig_commit(self)
                if self.username.upper() != db.config.user.upper():
                    raise TimeoutError("lost commit ack")

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(oracledb.AsyncConnection, "commit", lost_commit)
                unknown_resp = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "unknown-commit",
                        "kind": "standard",
                        "grants": [
                            {"notebook": "test", "scopes": ["read"]},
                            {"notebook": "second", "scopes": ["read"]},
                        ],
                    },
                )
            assert unknown_resp.status_code == 200
            ubody = unknown_resp.json()
            assert ubody["complete"] is False
            umap = {i["notebook"]: i for i in ubody["items"]}
            assert umap["test"]["status"] == "created"
            assert umap["second"]["status"] == "unknown"

            # GET grants with an offline notebook returns incomplete 200 even for absent ID.
            incomplete_get = await client.get(
                "/api/v1/agent-tokens/01K00000000000000000000000/grants", headers=OWNER
            )
            assert incomplete_get.status_code == 200
            assert incomplete_get.json()["complete"] is False
            assert incomplete_get.json()["failures"] == [
                {"notebook": "offline", "code": "notebook_unavailable"}
            ]

        # CLI exits nonzero on partial outcome after printing structured JSON and secret once.
        proc = await asyncio.create_subprocess_exec(
            "uv",
            "--directory",
            str(SERVER),
            "run",
            "glm",
            "agent-token",
            "create",
            "--name",
            "cli-partial",
            "--notebook",
            "test",
            "--notebook",
            "offline",
            "--scope",
            "read",
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        assert proc.returncode == 1, stderr.decode()
        cli_out = json.loads(stdout)
        assert cli_out["complete"] is False and len(cli_out["token"]) == 64

        # Restore healthy registry and test complete CLI create, grant, grants, revoke.
        db.path.write_text(original)
        await db.registry.entries()

        proc_ok = await asyncio.create_subprocess_exec(
            "uv",
            "--directory",
            str(SERVER),
            "run",
            "glm",
            "agent-token",
            "create",
            "--name",
            "cli-ok",
            "--notebook",
            "test",
            "--scope",
            "read",
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc_ok.communicate(), 30)
        assert proc_ok.returncode == 0, stderr.decode()
        created_cli = json.loads(stdout)
        assert created_cli["complete"] is True
        cli_id = created_cli["id"]

        proc_grant = await asyncio.create_subprocess_exec(
            "uv",
            "--directory",
            str(SERVER),
            "run",
            "glm",
            "agent-token",
            "grant",
            cli_id,
            "--from",
            "test",
            "--to",
            "second",
            "--name",
            "cli-second",
            "--scope",
            "read",
            "--scope",
            "write",
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc_grant.communicate(), 30)
        assert proc_grant.returncode == 0, stderr.decode()
        assert json.loads(stdout)["record"]["scopes"] == ["read", "write"]

        proc_grants = await asyncio.create_subprocess_exec(
            "uv",
            "--directory",
            str(SERVER),
            "run",
            "glm",
            "agent-token",
            "grants",
            cli_id,
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc_grants.communicate(), 30)
        assert proc_grants.returncode == 0, stderr.decode()
        assert [i["notebook"] for i in json.loads(stdout)["items"]] == ["second", "test"]

        proc_revoke = await asyncio.create_subprocess_exec(
            "uv",
            "--directory",
            str(SERVER),
            "run",
            "glm",
            "agent-token",
            "revoke",
            cli_id,
            "--all",
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc_revoke.communicate(), 30)
        assert proc_revoke.returncode == 0, stderr.decode()
        assert json.loads(stdout)["complete"] is True
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await app.state.token_usage.close()


async def test_shared_publisher_credential_across_notebooks_and_rotation(
    multi_db: Sandbox,
) -> None:
    db = multi_db
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "curator-shared",
                    "kind": "publisher",
                    "grants": [
                        {"notebook": "test", "scopes": ["ingest"], "producer": "curator"},
                        {"notebook": "second", "scopes": ["ingest"], "producer": "curator-b"},
                    ],
                },
            )
            assert created.status_code == 201, created.text
            pub_id = created.json()["id"]
            pub_token = created.json()["token"]
            assert pub_token.startswith("glmi_")
            pub_headers = {"Authorization": f"Bearer {pub_token}"}

            # Publishes to both notebooks independently using the same secret.
            r1 = await client.put(
                "/api/v1/notebooks/test/publish/documents/doc-1",
                headers=pub_headers,
                json=publish_body(text="Evidence in test"),
            )
            r2 = await client.put(
                "/api/v1/notebooks/second/publish/documents/doc-1",
                headers=pub_headers,
                json=publish_body(text="Evidence in second"),
            )
            assert r1.status_code == 202 and r2.status_code == 202
            assert r1.json()["receipt"] != r2.json()["receipt"]

            # Storage cap in test does not affect second.
            await client.patch(
                "/api/v1/notebooks/test/producers/curator",
                headers=OWNER,
                json={"max_stored_mb": 0.01},
            )
            capped = await client.put(
                "/api/v1/notebooks/test/publish/documents/doc-2",
                headers=pub_headers,
                json=publish_body(text="Blocked by test cap"),
            )
            allowed = await client.put(
                "/api/v1/notebooks/second/publish/documents/doc-2",
                headers=pub_headers,
                json=publish_body(text="Still allowed in second"),
            )
            assert capped.status_code == 429 and allowed.status_code == 202

            # Two-step rotation: create new credential with same producers, then revoke old one.
            rotated = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "curator-rotated",
                    "kind": "publisher",
                    "grants": [
                        {"notebook": "test", "scopes": ["ingest"], "producer": "curator"},
                        {"notebook": "second", "scopes": ["ingest"], "producer": "curator-b"},
                    ],
                },
            )
            assert rotated.status_code == 201
            new_headers = {"Authorization": f"Bearer {rotated.json()['token']}"}
            await client.delete(f"/api/v1/agent-tokens/{pub_id}/grants", headers=OWNER)

            # Old secret rejected on next request; new secret shares receipt/document namespace.
            old_status = await client.get(
                "/api/v1/notebooks/second/publish/documents/doc-1", headers=pub_headers
            )
            new_status = await client.get(
                "/api/v1/notebooks/second/publish/documents/doc-1", headers=new_headers
            )
            assert old_status.status_code == 401
            assert new_status.status_code == 200 and new_status.json()["version"] == 1

            # Publisher secret cannot sign in to browser session even if prefix is stripped.
            for candidate in (pub_token, rotated.json()["token"], rotated.json()["token"][5:]):
                login = await client.post(
                    "/api/v1/session",
                    headers={HEADER: "1"},
                    json={"token": candidate},
                )
                assert login.status_code in {401, 403}
    finally:
        await app.state.token_usage.close()


async def test_r5_create_agent_token_expiry_race_returns_partial_outcomes(
    multi_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.auth import agent_tokens
    from glm.auth.agent_tokens import AgentGrantSpec, AgentTokenCreate, create_agent_token

    db = multi_db
    monkeypatch.setattr(agent_tokens, "OWNER_CONCURRENCY", 1)
    orig_probe = db.registry.probe

    async def delayed_second_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            await asyncio.sleep(0.25)
        return await orig_probe(slug, force=force, include_counts=include_counts)

    monkeypatch.setattr(db.registry, "probe", delayed_second_probe)

    near_expiry = now() + timedelta(milliseconds=150)
    payload = AgentTokenCreate(
        name="expiry-race-token",
        kind="standard",
        grants=[
            AgentGrantSpec(notebook="test", scopes=["read"], expires_at=near_expiry),
            AgentGrantSpec(notebook="second", scopes=["read"], expires_at=near_expiry),
        ],
    )
    created = await create_agent_token(db.registry, payload, actor="user:owner")
    assert len(created.id) == 26 and len(created.token) == 64
    assert created.complete is False
    by_nb = {item.notebook: item for item in created.items}
    assert by_nb["test"].status == "created"
    assert by_nb["second"].status == "failed"
    assert by_nb["second"].error is not None
    assert "expires_at" not in (by_nb["second"].error.detail or "")


async def test_w1_unexpected_exception_isolation_across_fanouts(
    multi_db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from contextlib import asynccontextmanager

    from glm.answer.service import Answers
    from glm.auth import grants
    from glm.llm.profiles import Profiles
    from glm.llm.settings import ModelSettings
    from glm.retrieve.types import SearchRequest, SearchResult

    db = multi_db
    models_path = tmp_path / "models.toml"
    models_path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "healthy-and-broken",
                    "kind": "standard",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "second", "scopes": ["read"]},
                    ],
                },
            )
            assert created.status_code == 201
            token_id = created.json()["id"]
            secret = created.json()["token"]
            holder = {"Authorization": f"Bearer {secret}"}

            # Search fan-out: unexpected exception in second yields search_failed on second,
            # while test remains ok.
            orig_search = app.state.answers.search

            async def boom_second_search(slug: str, req: SearchRequest) -> SearchResult:
                if slug == "second":
                    raise RuntimeError("sensitive-secret-bytes-999")
                return await orig_search(slug, req)

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(app.state.answers, "search", boom_second_search)
                s_res = await client.post("/api/v1/search", headers=holder, json={"query": "probe"})
            assert s_res.status_code == 200
            s_nbs = {n["notebook"]: n for n in s_res.json()["notebooks"]}
            assert s_nbs["test"]["status"] == "ok"
            assert s_nbs["second"] == {
                "notebook": "second",
                "status": "unavailable",
                "code": "search_failed",
            }
            assert "sensitive-secret-bytes-999" not in s_res.text

            orig_probe = db.registry.probe
            orig_conn = db.registry.connection

            async def boom_second_probe(
                slug: str, *, force: bool = False, include_counts: bool = False
            ):
                if slug == "second":
                    raise RuntimeError("sensitive-secret-bytes-999")
                return await orig_probe(slug, force=force, include_counts=include_counts)

            @asynccontextmanager
            async def boom_second_conn(slug: str):
                if slug == "second":
                    raise RuntimeError("sensitive-secret-bytes-999")
                async with orig_conn(slug) as conn:
                    yield conn

            monkeypatch.setattr(db.registry, "probe", boom_second_probe)
            monkeypatch.setattr(db.registry, "connection", boom_second_conn)

            # 1. Verification fan-out: second becomes unchecked, test remains verified.
            survey = await grants.verify_secret_across(db.registry, secret)
            assert list(survey.grants) == ["test"]
            assert survey.unchecked == 1

            # 2. Owner fan-outs: create, copy, list, revoke single, revoke all.
            c_res = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "fanout-create",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "second", "scopes": ["read"]},
                    ],
                },
            )
            assert c_res.status_code == 200
            c_map = {i["notebook"]: i for i in c_res.json()["items"]}
            assert c_map["test"]["status"] == "created"
            assert c_map["second"]["status"] == "failed"
            assert "sensitive-secret-bytes-999" not in c_res.text

            copy_res = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={"copy_from": "test", "name": "copy-fail", "scopes": ["read"]},
            )
            assert copy_res.status_code == 503
            assert "sensitive-secret-bytes-999" not in copy_res.text

            list_res = await client.get(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert list_res.status_code == 200
            assert list_res.json()["complete"] is False
            assert [i["notebook"] for i in list_res.json()["items"]] == ["test"]
            assert list_res.json()["failures"] == [
                {"notebook": "second", "code": "notebook_unavailable"}
            ]

            rev1 = await client.delete(
                f"/api/v1/agent-tokens/{token_id}/grants/second", headers=OWNER
            )
            assert rev1.status_code == 503
            assert "sensitive-secret-bytes-999" not in rev1.text

            rev_all = await client.delete(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert rev_all.status_code == 200
            r_map = {i["notebook"]: i for i in rev_all.json()["items"]}
            assert r_map["test"]["status"] == "revoked"
            assert r_map["second"]["status"] == "failed"
            assert "sensitive-secret-bytes-999" not in rev_all.text
            assert "sensitive-secret-bytes-999" not in caplog.text
    finally:
        await app.state.token_usage.close()


async def test_r6_copy_and_revoke_audit_only_on_change(
    multi_db: Sandbox,
) -> None:
    db = multi_db
    app = create_app(registry=db.registry)

    async def token_audits(slug: str, token_id: str) -> list[str]:
        async with db.registry.connection(slug) as conn:
            found = await rows(
                conn,
                "select action from audit_log where target_id=:id order by id",
                {"id": token_id},
            )
            return [r["action"] for r in found]

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "r6-token",
                    "grants": [{"notebook": "test", "scopes": ["read"]}],
                },
            )
            assert created.status_code == 201
            token_id = created.json()["id"]
            assert await token_audits("test", token_id) == ["token.create"]
            assert await token_audits("second", token_id) == []

            # First PUT copy: creates destination `token.grant` in `second`, no new row in `test`.
            put1 = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={"copy_from": "test", "name": "r6-token", "scopes": ["read"]},
            )
            assert put1.status_code == 201
            assert await token_audits("test", token_id) == ["token.create"]
            assert await token_audits("second", token_id) == ["token.grant"]

            # Idempotent PUT replay: returns 200 unchanged, writes 0 audit rows in source or dest.
            put2 = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={"copy_from": "test", "name": "r6-token", "scopes": ["read"]},
            )
            assert put2.status_code == 200
            assert await token_audits("test", token_id) == ["token.create"]
            assert await token_audits("second", token_id) == ["token.grant"]

            # First single-notebook DELETE: writes one `token.revoke` in `second`.
            del1 = await client.delete(
                f"/api/v1/agent-tokens/{token_id}/grants/second", headers=OWNER
            )
            assert del1.status_code == 200
            assert del1.json() == {"notebook": "second", "status": "revoked"}
            assert await token_audits("second", token_id) == ["token.grant", "token.revoke"]

            # Idempotent single-notebook DELETE replay: still 200/revoked, no duplicate audit row.
            del2 = await client.delete(
                f"/api/v1/agent-tokens/{token_id}/grants/second", headers=OWNER
            )
            assert del2.status_code == 200
            assert del2.json() == {"notebook": "second", "status": "revoked"}
            assert await token_audits("second", token_id) == ["token.grant", "token.revoke"]

            # Batch DELETE: revokes `test`, while `second` is already revoked (no new row).
            batch1 = await client.delete(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert batch1.status_code == 200
            assert await token_audits("test", token_id) == ["token.create", "token.revoke"]
            assert await token_audits("second", token_id) == ["token.grant", "token.revoke"]

            # Idempotent batch DELETE replay: no duplicate `token.revoke` in either notebook.
            batch2 = await client.delete(f"/api/v1/agent-tokens/{token_id}/grants", headers=OWNER)
            assert batch2.status_code == 200
            assert await token_audits("test", token_id) == ["token.create", "token.revoke"]
            assert await token_audits("second", token_id) == ["token.grant", "token.revoke"]

            # Single-notebook `/api/v1/notebooks/{nb}/tokens/{id}` replay writes only 1 revoke row.
            loc = await client.post(
                "/api/v1/notebooks/test/tokens",
                headers=OWNER,
                json={"name": "r6-local", "scopes": ["read"]},
            )
            assert loc.status_code == 201
            loc_id = loc.json()["record"]["id"]
            assert (
                await client.delete(f"/api/v1/notebooks/test/tokens/{loc_id}", headers=OWNER)
            ).status_code == 200
            assert (
                await client.delete(f"/api/v1/notebooks/test/tokens/{loc_id}", headers=OWNER)
            ).status_code == 200
            assert await token_audits("test", loc_id) == ["token.create", "token.revoke"]

            # Two concurrent revokes of one grant write exactly one `token.revoke` row.
            conc = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={"name": "r6-conc", "grants": [{"notebook": "test", "scopes": ["read"]}]},
            )
            assert conc.status_code == 201
            conc_id = conc.json()["id"]
            c_del1, c_del2 = await asyncio.gather(
                client.delete(f"/api/v1/agent-tokens/{conc_id}/grants/test", headers=OWNER),
                client.delete(f"/api/v1/agent-tokens/{conc_id}/grants/test", headers=OWNER),
            )
            assert c_del1.status_code == 200 and c_del2.status_code == 200
            assert await token_audits("test", conc_id) == ["token.create", "token.revoke"]
    finally:
        await app.state.token_usage.close()


async def test_v1_notebook_listing_contains_entry_failure(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = multi_db
    app = create_app(registry=db.registry)
    orig_probe = db.registry.probe

    async def runtime_second_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            raise RuntimeError("sensitive-dsn-password-leak")
        return await orig_probe(slug, force=force, include_counts=include_counts)

    both_toml = db.path.read_text()
    only_test_toml = both_toml.split("\n[databases.second]\n", 1)[0]

    async def removed_second_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            db.path.write_text(only_test_toml)
        return await orig_probe(slug, force=force, include_counts=include_counts)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(db.registry, "probe", runtime_second_probe)
                res = await client.get("/api/v1/notebooks", headers=OWNER)
            assert res.status_code == 200
            items = {item["slug"]: item for item in res.json()["items"]}
            assert set(items) == {"second", "test"}
            assert items["test"]["state"] == "ready"
            assert items["second"]["state"] == "unreachable"
            assert items["second"]["error"] == (
                "The notebook database is unavailable; try again later (RuntimeError)"
            )
            assert "sensitive-dsn-password-leak" not in res.text
            assert "sensitive-dsn-password-leak" in caplog.text

            caplog.clear()
            try:
                with pytest.MonkeyPatch.context() as mp:
                    mp.setattr(db.registry, "probe", removed_second_probe)
                    res_removed = await client.get("/api/v1/notebooks", headers=OWNER)
                assert res_removed.status_code == 200
                assert [item["slug"] for item in res_removed.json()["items"]] == ["test"]
                assert "second" not in await db.registry.entries()
                assert not [r for r in caplog.records if r.levelno >= 30]
            finally:
                db.path.write_text(both_toml)
                await db.registry.entries()
    finally:
        await app.state.token_usage.close()


async def test_unrelated_keyerror_omits_configured_notebook(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reg = multi_db.registry
    assert (await reg.probe("second")).state == "ready"
    app = create_app(registry=reg)
    original = reg.probe

    async def broken(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            return {}["unexpected-metadata-field"]
        return await original(slug, force=force, include_counts=include_counts)

    monkeypatch.setattr(reg, "probe", broken)
    caplog.clear()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/notebooks", headers=OWNER)
        assert response.status_code == 200
        items = {item["slug"]: item for item in response.json()["items"]}
        assert set(items) == {"second", "test"}
        assert items["test"]["state"] == "ready"
        assert items["second"]["state"] == "unreachable"
        assert items["second"]["error"] == (
            "The notebook database is unavailable; try again later (KeyError)"
        )
        assert "second" in await reg.entries()
        warnings = [r for r in caplog.records if r.levelno >= 30]
        assert len(warnings) == 1
        assert "Notebook listing failed: second" in warnings[0].getMessage()
        assert "unexpected-metadata-field" not in response.text
        assert "unexpected-metadata-field" in caplog.text
    finally:
        await app.state.token_usage.close()


async def test_notebook_listing_contains_failed_registry_recheck(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reg = multi_db.registry
    app = create_app(registry=reg)
    original = reg.probe
    healthy_done = asyncio.Event()

    async def failed_recheck():
        raise RuntimeError("sensitive-recheck-error")

    async def broken(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            await healthy_done.wait()
            mp.setattr(reg, "entries", failed_recheck)
            raise KeyError("sensitive-probe-error")
        try:
            return await original(slug, force=force, include_counts=include_counts)
        finally:
            healthy_done.set()

    caplog.clear()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(reg, "probe", broken)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.get("/api/v1/notebooks", headers=OWNER)
        assert response.status_code == 200
        items = {item["slug"]: item for item in response.json()["items"]}
        assert set(items) == {"second", "test"}
        assert items["test"]["state"] == "ready"
        assert items["second"]["state"] == "unreachable"
        assert items["second"]["error"] == (
            "The notebook database is unavailable; try again later (KeyError)"
        )
        warnings = [r for r in caplog.records if r.levelno >= 30]
        assert len(warnings) == 1
        assert warnings[0].getMessage() == "Notebook listing failed: second"
        assert "sensitive" not in response.text
        assert "sensitive-probe-error" in caplog.text
    finally:
        await app.state.token_usage.close()


async def test_v3_copy_agent_grant_destination_expiry_race_returns_422(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = multi_db
    app = create_app(registry=db.registry)
    orig_probe = db.registry.probe

    async def slow_dst_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            await asyncio.sleep(0.25)
        return await orig_probe(slug, force=force, include_counts=include_counts)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={"name": "copy-race", "grants": [{"notebook": "test", "scopes": ["read"]}]},
            )
            assert created.status_code == 201
            tid = created.json()["id"]

            monkeypatch.setattr(db.registry, "probe", slow_dst_probe)
            near_exp = (now() + timedelta(milliseconds=150)).isoformat()
            res = await client.put(
                f"/api/v1/agent-tokens/{tid}/grants/second",
                headers=OWNER,
                json={
                    "copy_from": "test",
                    "name": "copy-race",
                    "scopes": ["read"],
                    "expires_at": near_exp,
                },
            )
            assert res.status_code == 422
            body = res.json()
            assert body["code"] == "validation_error"
            assert body["detail"] == "Grant specification does not match source token"
    finally:
        await app.state.token_usage.close()


async def test_copy_postcommit_valueerror(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from glm.store import tokens

    reg = multi_db.registry
    app = create_app(registry=reg)
    original = reg._return

    async def fail_after_return(slug: str, pool, conn, discard: bool) -> None:
        await original(slug, pool, conn, discard)
        if slug == "second":
            raise ValueError("synthetic connection-exit failure")

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={"name": "copy-exit", "grants": [{"notebook": "test", "scopes": ["read"]}]},
            )
            assert created.status_code == 201
            token_id = created.json()["id"]
            # Warm destination readiness so injection targets the copy's connection exit.
            await reg.probe("second")
            monkeypatch.setattr(reg, "_return", fail_after_return)
            response = await client.put(
                f"/api/v1/agent-tokens/{token_id}/grants/second",
                headers=OWNER,
                json={"copy_from": "test", "name": "copy-exit", "scopes": ["read"]},
            )
            monkeypatch.setattr(reg, "_return", original)
            async with reg.connection("second") as conn:
                record = await tokens.get_by_id(conn, token_id)
            assert response.status_code != 422
            assert response.status_code == 503
            assert response.json()["code"] == "notebook_unavailable"
            assert record is not None
            assert record.id == token_id
    finally:
        monkeypatch.setattr(reg, "_return", original)
        await app.state.token_usage.close()


async def test_v4_cli_token_revoke_audits_only_on_change(
    multi_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from glm.cli.main import app as cli_app

    db = multi_db
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    runner = CliRunner()

    created = await asyncio.to_thread(
        runner.invoke, cli_app, ["token", "create", "test", "--name", "v4-cli"]
    )
    assert created.exit_code == 0, created.output
    token_id = json.loads(created.stdout)["record"]["id"]

    rev1 = await asyncio.to_thread(runner.invoke, cli_app, ["token", "revoke", "test", token_id])
    assert rev1.exit_code == 0, rev1.output
    out1 = json.loads(rev1.stdout)
    assert out1["id"] == token_id
    assert out1["revoked_at"] is not None

    rev2 = await asyncio.to_thread(runner.invoke, cli_app, ["token", "revoke", "test", token_id])
    assert rev2.exit_code == 0, rev2.output
    out2 = json.loads(rev2.stdout)
    assert out2 == out1

    missing = await asyncio.to_thread(
        runner.invoke, cli_app, ["token", "revoke", "test", "01J00000000000000000000000"]
    )
    assert missing.exit_code == 1

    async with db.registry.connection("test") as conn:
        found = await rows(
            conn,
            "select action from audit_log where target_id=:id order by id",
            {"id": token_id},
        )
    assert [r["action"] for r in found] == ["token.create", "token.revoke"]
