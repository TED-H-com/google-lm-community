"""Publisher document listing contract: isolation, binary keyset paging, states, and gate."""

import oracledb
import pytest
from conftest import Sandbox
from test_api_exposure import OWNER, client_for
from test_publish import BASE, body, credential, finish

from glm.db.sql import execute, transaction
from glm.dto import TokenCreate
from glm.store import tokens


async def test_empty_producer_gets_empty_items_and_null_cursor(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    headers = await credential(db)
    db.registry.settings.readiness_ttl = 300
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update access_tokens set last_used_at=systimestamp")
    async with client_for(db) as client:
        # Warm readiness probe before counting statements.
        await client.get(BASE + "/producer", headers=headers)
        calls: list[str] = []
        original_execute = oracledb.AsyncCursor.execute

        async def counted(cursor, statement, *args, **kwargs):
            calls.append(" ".join(statement.split()))
            return await original_execute(cursor, statement, *args, **kwargs)

        monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
        response = await client.get(BASE + "/documents", headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"items": [], "next_cursor": None}
        assert len(calls) <= 2


async def test_two_producers_see_only_own_documents(db: Sandbox):
    curator_headers = await credential(db, "curator")
    other_headers = await credential(db, "other")
    async with client_for(db) as client:
        for key in ("shared-key", "curator-only"):
            r = await client.put(BASE + f"/documents/{key}", headers=curator_headers, json=body())
            assert r.status_code == 202, r.text
            await finish(db, r.json()["receipt"])
        for key in ("shared-key", "other-only"):
            r = await client.put(BASE + f"/documents/{key}", headers=other_headers, json=body())
            assert r.status_code == 202, r.text
        await client.delete(
            BASE + "/documents/other-only?expected_version=1", headers=other_headers
        )

        curator_list = await client.get(BASE + "/documents", headers=curator_headers)
        assert curator_list.status_code == 200, curator_list.text
        curator_body = curator_list.json()
        assert curator_body["next_cursor"] is None
        assert [item["doc_key"] for item in curator_body["items"]] == [
            "curator-only",
            "shared-key",
        ]
        for item in curator_body["items"]:
            single = await client.get(
                BASE + f"/documents/{item['doc_key']}", headers=curator_headers
            )
            assert single.status_code == 200
            assert {k: v for k, v in item.items() if k != "doc_key"} == single.json()

        other_list = await client.get(BASE + "/documents", headers=other_headers)
        assert other_list.status_code == 200, other_list.text
        other_body = other_list.json()
        assert other_body["next_cursor"] is None
        assert [item["doc_key"] for item in other_body["items"]] == ["other-only", "shared-key"]
        for item in other_body["items"]:
            single = await client.get(BASE + f"/documents/{item['doc_key']}", headers=other_headers)
            assert single.status_code == 200
            assert {k: v for k, v in item.items() if k != "doc_key"} == single.json()
        assert curator_body["items"][1]["receipt"] != other_body["items"][1]["receipt"]


async def test_five_documents_paged_in_binary_order(db: Sandbox):
    headers = await credential(db)
    # In linguistic order "alpha" precedes "Bravo" and "Zulu"; in binary code-point order
    # all uppercase ASCII letters ('A'=65..'Z'=90) precede lowercase ('a'=97..'z'=122).
    keys = ["bravo", "Alpha", "alpha", "Zulu", "Bravo"]
    expected_order = ["Alpha", "Bravo", "Zulu", "alpha", "bravo"]
    assert sorted(keys) == expected_order
    assert sorted(keys, key=str.lower) != expected_order

    async with client_for(db) as client:
        for key in keys:
            r = await client.put(BASE + f"/documents/{key}", headers=headers, json=body())
            assert r.status_code == 202, r.text
            await finish(db, r.json()["receipt"])

        pages: list[list[str]] = []
        cursor: str | None = None
        while True:
            params: dict[str, int | str] = {"limit": 2}
            if cursor is not None:
                params["cursor"] = cursor
            response = await client.get(BASE + "/documents", headers=headers, params=params)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            payload = response.json()
            pages.append([item["doc_key"] for item in payload["items"]])
            cursor = payload["next_cursor"]
            if cursor is None:
                break

        assert pages == [["Alpha", "Bravo"], ["Zulu", "alpha"], ["bravo"]]
        assert [k for page in pages for k in page] == expected_order


async def test_states_and_single_document_equivalence(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        # 1. ready
        ready = await client.put(BASE + "/documents/doc-ready", headers=headers, json=body())
        assert ready.status_code == 202, ready.text
        await finish(db, ready.json()["receipt"])

        # 2. failed
        failed = await client.put(
            BASE + "/documents/doc-failed",
            headers=headers,
            files={
                "document": (
                    None,
                    '{"expected_version":null,"provenance":"original","title":"Bad",'
                    '"media_type":"application/x-unknown"}',
                    "application/json",
                ),
                "file": ("bad.bin", b"not supported"),
            },
        )
        assert failed.status_code == 202, failed.text
        await finish(db, failed.json()["receipt"], fail=True)

        # 3. blocked (owner deleted)
        blocked = await client.put(BASE + "/documents/doc-blocked", headers=headers, json=body())
        assert blocked.status_code == 202, blocked.text
        blocked_sid = await finish(db, blocked.json()["receipt"])
        deleted = await client.delete(
            f"/api/v1/notebooks/test/sources/{blocked_sid}", headers=OWNER
        )
        assert deleted.status_code == 204, deleted.text

        # 4. retracted
        retracted = await client.put(
            BASE + "/documents/doc-retracted", headers=headers, json=body()
        )
        assert retracted.status_code == 202, retracted.text
        await finish(db, retracted.json()["receipt"])
        del_resp = await client.delete(
            BASE + "/documents/doc-retracted?expected_version=1", headers=headers
        )
        assert del_resp.status_code == 200, del_resp.text

        # 5. queued (created last so earlier finish() calls claim their own jobs)
        queued = await client.put(BASE + "/documents/doc-queued", headers=headers, json=body())
        assert queued.status_code == 202, queued.text

        listing = await client.get(BASE + "/documents", headers=headers)
        assert listing.status_code == 200, listing.text
        payload = listing.json()
        assert payload["next_cursor"] is None
        by_key = {item["doc_key"]: item for item in payload["items"]}
        assert {k: v["state"] for k, v in by_key.items()} == {
            "doc-blocked": "blocked",
            "doc-failed": "failed",
            "doc-queued": "queued",
            "doc-ready": "ready",
            "doc-retracted": "retracted",
        }
        for key, item in by_key.items():
            single = await client.get(BASE + f"/documents/{key}", headers=headers)
            assert single.status_code == 200, single.text
            assert {k: v for k, v in item.items() if k != "doc_key"} == single.json()


async def test_owner_changed_matches_single_document_status(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        # 1. Untouched ready document: no owner_changed.
        clean = await client.put(BASE + "/documents/clean", headers=headers, json=body())
        assert clean.status_code == 202
        await finish(db, clean.json()["receipt"])

        # 2. Owner-deleted and still held: owner_changed=True.
        held = await client.put(BASE + "/documents/held", headers=headers, json=body())
        assert held.status_code == 202
        held_sid = await finish(db, held.json()["receipt"])
        assert (
            await client.delete(
                f"/api/v1/notebooks/test/sources/{held_sid}",
                headers=OWNER,
            )
        ).status_code == 204

        # 3. Owner-deleted and released with recreate: state is ready, owner_changed=True.
        resumed = await client.put(BASE + "/documents/resumed", headers=headers, json=body())
        assert resumed.status_code == 202
        resumed_sid = await finish(db, resumed.json()["receipt"])
        assert (
            await client.delete(
                f"/api/v1/notebooks/test/sources/{resumed_sid}",
                headers=OWNER,
            )
        ).status_code == 204
        assert (
            await client.post(
                "/api/v1/notebooks/test/producers/curator/documents/resumed/release",
                headers=OWNER,
                json={"expected_version": 1, "mode": "recreate"},
            )
        ).status_code == 204

        # 4. Owner-deleted, released, and republished by producer: owner_changed absent again.
        refreshed = await client.put(BASE + "/documents/refreshed", headers=headers, json=body())
        assert refreshed.status_code == 202
        refreshed_sid = await finish(db, refreshed.json()["receipt"])
        assert (
            await client.delete(
                f"/api/v1/notebooks/test/sources/{refreshed_sid}",
                headers=OWNER,
            )
        ).status_code == 204
        assert (
            await client.post(
                "/api/v1/notebooks/test/producers/curator/documents/refreshed/release",
                headers=OWNER,
                json={"expected_version": 1, "mode": "recreate"},
            )
        ).status_code == 204
        reput = await client.put(BASE + "/documents/refreshed", headers=headers, json=body(1))
        assert reput.status_code == 202
        await finish(db, reput.json()["receipt"])

        # 5. Fenced / retracted document (replay_allowed=0, operation='retract'): no owner_changed.
        fenced = await client.delete(BASE + "/documents/fenced?expected_version=0", headers=headers)
        assert fenced.status_code == 200

        listing = await client.get(BASE + "/documents", headers=headers)
        assert listing.status_code == 200, listing.text
        items = {item["doc_key"]: item for item in listing.json()["items"]}
        assert {k for k, v in items.items() if "owner_changed" in v} == {"held", "resumed"}
        assert items["held"]["owner_changed"] is True
        assert items["resumed"]["owner_changed"] is True
        for key, item in items.items():
            single = (await client.get(BASE + f"/documents/{key}", headers=headers)).json()
            assert ("owner_changed" in item) == ("owner_changed" in single)
            assert {k: v for k, v in item.items() if k != "doc_key"} == single


async def test_invalid_limit_and_malformed_cursor_refused(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        for query in ("limit=0", "limit=501", "cursor=bad/cursor", "cursor=-bad", "cursor="):
            response = await client.get(f"{BASE}/documents?{query}", headers=headers)
            assert response.status_code == 422, (query, response.text)
            assert response.headers["content-type"] == "application/problem+json"
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {
                "type": "about:blank",
                "title": "Validation error",
                "status": 422,
                "code": "validation_error",
            }


async def test_publisher_gate_allows_get_documents_and_refuses_others(db: Sandbox):
    headers = await credential(db)
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    reader_headers = {"Authorization": f"Bearer {reader.token}"}

    async with client_for(db) as client:
        ok = await client.get(BASE + "/documents", headers=headers)
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"items": [], "next_cursor": None}

        # Non-GET methods on /publish/documents are refused by PublisherGate with 403.
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            denied = await client.request(method, BASE + "/documents", headers=headers)
            assert denied.status_code == 403, (method, denied.text)
            assert denied.json()["code"] == "insufficient_scope"

        # Routes the gate refused before remain refused with 403 for glmi_ credentials.
        for method, path in (
            ("GET", "/api/v1/notebooks/test/sources"),
            ("GET", "/api/v1/notebooks/test/jobs"),
            ("GET", "/api/v1/me/notebooks"),
            ("POST", "/api/v1/search"),
            ("PATCH", "/api/v1/notebooks/test/producers/curator"),
        ):
            denied = await client.request(method, path, headers=headers)
            assert denied.status_code == 403, (method, path, denied.text)
            assert denied.json()["code"] == "insufficient_scope"

        # Non-publisher credentials cannot call GET /publish/documents.
        for bad_hdr in ({}, OWNER, reader_headers):
            unauth = await client.get(BASE + "/documents", headers=bad_hdr)
            assert unauth.status_code == 401, unauth.text
            assert unauth.json()["code"] == "unauthorized"
