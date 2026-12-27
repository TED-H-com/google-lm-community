"""Real-Oracle protocol and projection regressions; fixtures are independently authored."""

import asyncio
import hashlib
import json
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from uuid import uuid4

import httpx
import pytest
from conftest import Sandbox, present
from pydantic import SecretStr

from glm.api.app import create_app
from glm.db.sql import execute, rows, transaction
from glm.dto import ChunkInput, SourceCreate
from glm.joplin import projection, writeback
from glm.joplin.format import InvalidItem, parse, serialize
from glm.store import blobs, sources
from glm.store import joplin as store

STAMP = "2026-01-01T00:00:00.000Z"


def note(ident: str, body: str = "繁體中文 😀 𠮷 English", **props) -> bytes:
    return serialize(
        ident,
        1,
        props.pop("title", "研究"),
        body,
        created_time=STAMP,
        updated_time=props.pop("updated_time", STAMP),
        **props,
    )


@pytest.fixture
async def client(db: Sandbox):
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://not-local"
    ) as http:
        http.headers["Authorization"] = "Bearer test-owner"
        result = await http.post("/api/v1/notebooks/test/joplin/enable")
        assert result.status_code == 200, result.text
        settings = result.json()
        http.headers.pop("Authorization")
        http.auth = httpx.BasicAuth(settings["username"], settings["password"])
        yield http
    await app.state.token_usage.close()


async def drain(db: Sandbox) -> None:
    for _ in range(100):
        async with db.connection() as conn, transaction(conn):
            if not await projection.batch(conn):
                return
    raise AssertionError("projection did not drain")


async def put(client: httpx.AsyncClient, path: str, data: bytes) -> httpx.Response:
    result = await client.put(
        "/dav/test/" + path, content=data, headers={"If-None-Match": "JoplinIgnore-42"}
    )
    assert result.status_code in {201, 204}, result.text
    return result


async def listing(client: httpx.AsyncClient) -> dict[str, int]:
    result = await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    assert result.status_code == 207, result.text
    root = ET.fromstring(result.content)
    found = {}
    for entry in root.findall("{DAV:}response"):
        path = entry.findtext("{DAV:}href", "").removeprefix("/dav/test/")
        if path:
            date = entry.findtext(".//{DAV:}getlastmodified", "")
            found[path] = int(parsedate_to_datetime(date).timestamp())
    return found


class ClientDouble:
    """Study §3.2/3.4: timestamp tie sets, pages, local equality and upload conflict check."""

    def __init__(self, http: httpx.AsyncClient, enhanced: bool = False):
        self.http, self.enhanced = http, enhanced
        self.notes: dict[str, bytes] = {}
        self.remote: dict[str, int] = {}
        self.timestamp = 0
        self.at_timestamp: set[str] = set()
        self.downloads = 0

    async def upload(self, path: str, data: bytes) -> None:
        if path in self.notes:
            stat = await self.http.request("PROPFIND", "/dav/test/" + path, headers={"Depth": "0"})
            assert stat.status_code == 207
            old = await self.http.get("/dav/test/" + path)
            assert (
                parse(old.content).props["updated_time"]
                <= parse(self.notes[path]).props["updated_time"]
            )
        await put(self.http, path, data)
        self.notes[path] = data

    async def sync(self) -> None:
        paths = {p: t for p, t in (await listing(self.http)).items() if p.endswith(".md")}
        deleted = self.notes.keys() - paths.keys()
        if self.notes and len(deleted) / len(self.notes) >= 0.9:
            raise RuntimeError("failSafe")
        for path in deleted:
            del self.notes[path]
        changed = []
        for path, stamp in sorted(paths.items(), key=lambda entry: entry[1]):
            if self.enhanced:
                include = self.remote.get(path) != stamp
            else:
                include = stamp > self.timestamp or (
                    stamp == self.timestamp and path not in self.at_timestamp
                )
            if not include:
                continue
            changed.append(path)
            if stamp > self.timestamp:
                self.timestamp, self.at_timestamp = stamp, set()
            self.at_timestamp.add(path)
            self.remote[path] = stamp
        for offset in range(0, len(changed), 50):
            assert (await self.http.get("/dav/test/info.json")).status_code == 200
            for path in changed[offset : offset + 50]:
                response = await self.http.get("/dav/test/" + path)
                assert response.status_code == 200, response.text
                incoming = parse(response.content)
                if (
                    path not in self.notes
                    or incoming.props["updated_time"]
                    > parse(self.notes[path]).props["updated_time"]
                ):
                    self.notes[path] = response.content
                self.downloads += 1


@pytest.mark.parametrize("body", ["", "😀𠮷\r\n第一行\n\nid: body property\nlast", "末尾\n\n"])
def test_format_offsets(body: str) -> None:
    ident = uuid4().hex
    raw = note(ident, body, title="", author="a\nb\\n")
    parsed = parse(raw, f"{ident}.md")
    assert parsed.body == body
    assert raw[parsed.body_byte_start : parsed.body_byte_end].decode() == body
    assert raw.decode()[parsed.body_start : parsed.body_end] == body
    assert parsed.props["author"] == "a\nb\\n"
    assert not raw.endswith(b"\n")
    for data in (
        b"nonsense",
        b"id: x\ntype_: 1",
        raw + b"\n",
        raw.replace(b"type_: 1", b"type_: 0"),
    ):
        with pytest.raises(InvalidItem):
            parse(data, f"{ident}.md")


async def test_dav_roundtrip_auth_paths_and_ranges(
    client: httpx.AsyncClient, db: Sandbox, monkeypatch
) -> None:
    ident = uuid4().hex
    no_auth = await client.get("/dav/test/info.json", auth=("user", "wrong"))
    assert no_auth.status_code == 401 and "www-authenticate" in no_auth.headers
    # A notebook that does not exist answers exactly like a token that does not work: never
    # 404 (a sync client reads that as "deleted"), and nothing that tells the two apart.
    absent = await client.get("/dav/absent/info.json")
    assert (absent.status_code, absent.text) == (no_auth.status_code, no_auth.text)
    for path in ("/dav/test", "/dav/test/", "/dav/test/.resource/"):
        assert (await client.request("PROPFIND", path, headers={"Depth": "0"})).status_code == 207
    assert (await client.request("MKCOL", "/dav/test/.resource/")).status_code == 405
    assert (await client.options("/dav/test/")).headers["dav"] == "1"
    assert (await client.delete("/dav/test/info.json")).status_code == 403
    bad = await client.put(f"/dav/test/{ident}.md", content=b"poison")
    assert bad.status_code == 422 and "text/plain" in bad.headers["content-type"]
    assert f"{ident}.md" not in await listing(client)
    for path in ("%2e%2e/foo", "temp//odd", "temp/%5cfoo", "%252e%252e/foo"):
        assert (await client.put("/dav/test/" + path, content=b"x")).status_code == 422
    xml = await client.request(
        "PROPFIND",
        "/dav/test/",
        headers={"Depth": "1"},
        content=b'<!DOCTYPE x [<!ENTITY x SYSTEM "file:///etc/passwd">]><x>&x;</x>',
    )
    assert xml.status_code == 207 and b"root:" not in xml.content
    raw = note(ident, "\r\n😀𠮷\n\na: b")
    await put(client, f"{ident}.md", raw)
    assert (await client.get(f"/dav/test/{ident}.md")).content == raw
    stamp = (await listing(client))[f"{ident}.md"]
    await put(client, f"{ident}.md", raw)
    assert (await listing(client))[f"{ident}.md"] == stamp
    payload = b"a\x00b\xff" * 10000
    await put(client, f".resource/{ident}", payload)
    result = await client.get(f"/dav/test/.resource/{ident}", headers={"Range": "bytes=5-111"})
    assert result.status_code == 206 and result.content == payload[5:112]
    assert (
        await client.get(f"/dav/test/.resource/{ident}", headers={"Range": "bytes=-7"})
    ).content == payload[-7:]
    assert (
        await client.get(f"/dav/test/.resource/{ident}", headers={"Range": "bytes=500000-"})
    ).status_code == 416
    async with db.connection() as conn:
        assert await blobs.exists(conn, hashlib.sha256(payload).hexdigest())
    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "1")
    assert (
        await client.put("/dav/test/.resource/big", content=b"x" * (1024 * 1024 + 1))
    ).status_code == 413


@pytest.mark.parametrize("enhanced", [False, True])
async def test_two_clients_delta_pages_and_fail_safe(
    client: httpx.AsyncClient, enhanced: bool
) -> None:
    a, b = ClientDouble(client, enhanced), ClientDouble(client, enhanced)
    for index in range(55):
        ident = f"{index:032x}"
        await a.upload(f"{ident}.md", note(ident))
    await a.sync()
    await b.sync()
    assert a.notes == b.notes and len(b.notes) == 55
    before = b.downloads
    await b.sync()
    assert b.downloads == before
    path = next(iter(a.notes))
    await b.upload(path, note(path[:-3], "edit B 中文", updated_time="2026-02-01T00:00:00.000Z"))
    await a.sync()
    assert parse(a.notes[path]).body == "edit B 中文"
    await a.upload(path, note(path[:-3], "edit A English", updated_time="2026-03-01T00:00:00.000Z"))
    await b.sync()
    assert parse(b.notes[path]).body == "edit A English"
    await client.delete("/dav/test/" + path)
    await b.sync()
    assert path not in b.notes
    for path in list(b.notes):
        await client.delete("/dav/test/" + path)
    with pytest.raises(RuntimeError, match="failSafe"):
        await b.sync()
    assert len(b.notes) == 54


async def test_concurrent_clock_commit_order_and_recreate(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    ident = uuid4().hex
    await put(client, f"{ident}.md", note(ident))
    first = (await listing(client))[f"{ident}.md"]
    await asyncio.gather(
        *(put(client, f"{ident}.md", note(ident, f"concurrent {n}")) for n in range(8))
    )
    latest = (await listing(client))[f"{ident}.md"]
    assert latest >= first + 8
    async with db.connection() as conn:
        history = await rows(
            conn,
            "select seq,mtime_s from joplin_history where path=:p order by seq",
            {"p": f"{ident}.md"},
        )
        assert len(history) == 8
        assert [r["mtime_s"] for r in history] == sorted({r["mtime_s"] for r in history})
    await client.delete(f"/dav/test/{ident}.md")
    await put(client, f"{ident}.md", note(ident, "recreated"))
    assert (await listing(client))[f"{ident}.md"] > latest
    # New process/registry has no in-memory clock. Durable state alone governs new paths.
    async with db.connection() as conn, transaction(conn):
        clock = await store.state(conn)
        future = clock["last_mtime"] + 10
        await execute(conn, "update joplin_state set last_mtime=:m", {"m": future})
    other = uuid4().hex
    await put(client, f"{other}.md", note(other))
    assert (await listing(client))[f"{other}.md"] >= future


async def test_projection_metadata_ocr_trash_encryption(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    ident, folder, tag, relation, resource = (uuid4().hex for _ in range(5))
    raw = note(
        ident,
        f'<p>台灣😀𠮷</p><img src=":/{resource}">',
        parent_id=folder,
        markup_language=2,
        source_url="https://example.test/clip",
        is_todo=1,
        todo_due=123,
    )
    await put(client, f"{ident}.md", raw)
    await drain(db)
    async with db.connection() as conn:
        assert present(await store.catalog_item(conn, ident))["skip_reason"] == "missing_folder"
    await put(client, f"{folder}.md", serialize(folder, 2, "Welcome!", updated_time=STAMP))
    await put(client, f"{tag}.md", serialize(tag, 5, "研究", updated_time=STAMP))
    await put(client, f"{relation}.md", serialize(relation, 6, "", note_id=ident, tag_id=tag))
    # Metadata first is recoverable even though genuine clients upload bytes first.
    await put(
        client,
        f"{resource}.md",
        serialize(
            resource,
            4,
            "scan.png",
            mime="image/png",
            file_extension="png",
            ocr_text="掃描臺灣 😀𠮷",
        ),
    )
    assert (await client.get(f"/dav/test/.resource/{resource}")).status_code == 503
    assert (
        await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    ).status_code == 503
    await put(client, f".resource/{resource}", b"image data")
    await drain(db)
    async with db.connection() as conn:
        link = present(await store.link(conn, ident))
        source_id = link["source_id"]
        source = present(await sources.get(conn, source_id))
        assert source.origin_uri == "https://example.test/clip" and source.media_type == "text/html"
        assert source.metadata["managed_by"] == "joplin" and source.metadata["tags"] == ["研究"]
        assert "joplin_ocr" not in source.metadata
        assert source.metadata["is_todo"] == 1 and source.metadata["todo_due"] == 123
        assert source.metadata["markup_language"] == 2
        assert source.metadata["folder_path"] == "Welcome!"
        queued = await rows(conn, "select payload,dedupe_key from jobs where kind='source.ingest'")
        assert len(queued) == 2  # note + searchable OCR transcript
        assert any(j["payload"]["media_type"] == "text/html" for j in queued)
    await put(client, f"{folder}.md", serialize(folder, 2, "研究資料", updated_time=STAMP))
    await drain(db)
    async with db.connection() as conn:
        assert present(await sources.get(conn, source_id)).metadata["folder_path"] == "研究資料"
        assert len(await rows(conn, "select id from jobs where kind='source.ingest'")) == 2
    await put(client, f"{ident}.md", note(ident, "trashed", parent_id=folder, deleted_time=12))
    await drain(db)
    async with db.connection() as conn:
        assert await sources.get(conn, source_id) is None
    await put(client, f"{ident}.md", raw)
    await drain(db)
    async with db.connection() as conn, transaction(conn):
        assert await sources.get(conn, source_id)
        text = "secret😀𠮷"
        await sources.add_version(
            conn,
            source_id,
            text,
            [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
            raw_sha256=link["ingest_sha"],
            embeddings=[[0.1] * 384],
        )
    await put(
        client,
        f"{ident}.md",
        note(
            ident, "", parent_id=folder, encryption_applied=1, encryption_cipher_text="JED01cipher"
        ),
    )
    await drain(db)
    async with db.connection() as conn:
        assert await sources.get(conn, source_id, include_deleted=True) is None
        assert not await rows(conn, "select * from chunks where source_id=:id", {"id": source_id})
        assert not await rows(
            conn, "select * from joplin_history where path=:p", {"p": f"{ident}.md"}
        )
        assert await rows(conn, "select id from audit_log where action='joplin.plaintext.purged'")
    assert (await client.get(f"/dav/test/{ident}.md")).content.endswith(b"type_: 1")


async def test_writeback_identity_client_wins_and_trash(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn,
            SourceCreate(
                kind="note", title="Daily digest", provenance="derived", created_by="studio"
            ),
        )
        await sources.add_version(conn, source.id, "模型摘要 😀𠮷", [])
        assert await writeback.publish(conn, source.id)
        link = present(await store.source_link(conn, source.id))
        ident = link["item_id"]
        raw = present(await store.get_bytes(conn, f"{ident}.md"))
        item = parse(raw)
        assert item.props["deleted_time"] == "0" and item.body == "模型摘要 😀𠮷"
    await drain(db)
    async with db.connection() as conn, transaction(conn):
        assert len((await sources.list_sources(conn)).items) == 1
        await sources.soft_delete(conn, source.id)
        assert await writeback.publish(conn, source.id)
        assert parse(present(await store.get_bytes(conn, f"{ident}.md"))).number("deleted_time") > 0
    edited = note(
        ident,
        "人類修改",
        parent_id=item.props["parent_id"],
        updated_time="2026-10-01T00:00:00.000Z",
    )
    await put(client, f"{ident}.md", edited)
    # Even before projection runs, CAS must detect ownership loss.
    async with db.connection() as conn, transaction(conn):
        assert not await writeback.publish(conn, source.id)
    await drain(db)
    async with db.connection() as conn, transaction(conn):
        same = present(await sources.get(conn, source.id))
        assert same.provenance == "derived" and same.metadata["managed_by"] == "joplin"
        assert not await writeback.publish(conn, source.id)
        assert await store.get_bytes(conn, f"{ident}.md") == edited


async def test_legacy_creation_sequence_and_document_delete(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    # Preseeded v3 is the supported new-target path. Legacy migration writes are tolerated
    # too, and never mutate the client's info.json representation.
    for path in ("locks/", "temp/", ".resource/", ".sync/", ".lock/"):
        assert (await client.request("MKCOL", "/dav/test/" + path)).status_code == 405
    for version in (1, 2, 3):
        if version < 3:
            await put(client, ".sync/version.txt", str(version).encode())
        raw = json.dumps({"version": version}).encode()
        await put(client, "info.json", raw)
        assert (await client.get("/dav/test/info.json")).content == raw
    ident = uuid4().hex
    await put(client, f".resource/{ident}", b"%PDF attachment")
    await put(client, f"{ident}.md", serialize(ident, 4, "Evidence", mime="application/pdf"))
    await drain(db)
    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]
        assert present(await sources.get(conn, source_id)).kind == "file"
    assert (await client.delete(f"/dav/test/{ident}.md")).status_code == 204
    assert (await client.delete(f"/dav/test/.resource/{ident}")).status_code == 204
    await drain(db)
    async with db.connection() as conn:
        assert await sources.get(conn, source_id) is None


async def test_unready_dav_never_looks_empty(raw_db: Sandbox) -> None:
    app = create_app(registry=raw_db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        for path in ("/dav/test/", "/dav/test/info.json", "/dav/missing/info.json"):
            for method in ("GET", "PROPFIND"):
                # Credentials are asked for first, whatever the state of the notebook.
                assert (await http.request(method, path)).status_code == 401
        for path in ("/dav/test/", "/dav/test/info.json"):
            for method in ("GET", "PROPFIND"):
                answer = await http.request(method, path, auth=("joplin", "any-token"))
                assert answer.status_code == 401, answer.text
    await app.state.token_usage.close()


async def test_encryption_suspends_document_ocr_and_purges_history(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    from glm.joplin.projection import ocr_id

    ident = uuid4().hex
    plain = b"%PDF plaintext scanner image"
    await put(client, f".resource/{ident}", plain)
    await put(
        client,
        f"{ident}.md",
        serialize(ident, 4, "Scan", mime="application/pdf", ocr_text="秘密😀𠮷"),
    )
    await drain(db)
    async with db.connection() as conn:
        assert len((await sources.list_sources(conn)).items) == 2
        transcript = present(await store.link(conn, ocr_id(ident)))["ingest_sha"]
    await put(client, "info.json", b'{"version":3,"e2ee":{"value":true,"updatedTime":100}}')
    await drain(db)
    async with db.connection() as conn, transaction(conn):
        assert not (await sources.list_sources(conn)).items
        await store.mark_all(conn)
    await drain(db)
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
    await put(client, f".resource/{ident}", b"JED01encrypted-resource")
    await put(
        client,
        f"{ident}.md",
        serialize(ident, 4, "", encryption_applied=1, encryption_blob_encrypted=1),
    )
    await drain(db)
    async with db.connection() as conn:
        assert not await blobs.exists(conn, transcript)
        assert not await blobs.exists(conn, hashlib.sha256(plain).hexdigest())
        assert not await rows(
            conn, "select path from joplin_history where path=:p", {"p": f".resource/{ident}"}
        )


async def test_restore_preserves_disabled_state_on_client_edit(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    async with db.connection() as conn, transaction(conn):
        digest = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title="Daily digest",
                provenance="derived",
                enabled=False,
                created_by="learn",
            ),
        )
        await sources.add_version(conn, digest.id, "Digest v1", [])
        assert await writeback.publish(conn, digest.id)
        ident = present(await store.source_link(conn, digest.id))["item_id"]
        await sources.soft_delete(conn, digest.id)
    await put(
        client,
        f"{ident}.md",
        note(
            ident,
            "Digest v2 edited in Joplin",
            title="Daily digest",
            updated_time="2026-01-02T00:00:00.000Z",
        ),
    )
    await drain(db)
    async with db.connection() as conn:
        restored = present(await sources.get(conn, digest.id))
        assert restored.deleted_at is None
        assert restored.enabled is False


async def test_restore_does_not_enable_deleted_joplin_original(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title="Excluded original",
                enabled=False,
                metadata={"managed_by": "joplin"},
            ),
        )
        await sources.soft_delete(conn, source.id)
        await store.restore(conn, source.id)
        restored = present(await sources.get(conn, source.id))
        assert restored.deleted_at is None
        assert restored.enabled is False


async def test_dav_verified_token_receives_readiness_503_and_retry_after(
    client: httpx.AsyncClient, db: Sandbox, monkeypatch
) -> None:
    from glm.dto import DatabaseInfo, TokenCreate
    from glm.store import tokens

    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))

    # Unknown notebook answers 401, just like a wrong password.
    absent = await client.get("/dav/absent/info.json")
    wrong = await client.get("/dav/test/info.json", auth=("user", "x" * 64))
    assert absent.status_code == 401 and "www-authenticate" in absent.headers
    assert (absent.status_code, absent.text) == (wrong.status_code, wrong.text)

    # Real migration-pending state in Oracle: unverified gets 401, missing scope gets 403,
    # verified joplin token gets 503 notebook_needs_migration without Retry-After.
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update schema_migrations set checksum='unapplied' "
            "where version=(select max(version) from schema_migrations)",
        )
    db.registry.invalidate(db.slug)
    mig = await client.get("/dav/test/info.json")
    assert mig.status_code == 503
    assert "notebook_needs_migration" in mig.text
    assert "retry-after" not in mig.headers
    assert (await client.get("/dav/test/info.json", auth=("user", "x" * 64))).status_code == 401
    assert (await client.get("/dav/test/info.json", auth=("user", reader.token))).status_code == 403

    # Stopped database: 503 notebook_stopped without Retry-After.
    async def stopped_probe(
        slug: str, *, force: bool = False, include_counts: bool = False
    ) -> DatabaseInfo:
        return DatabaseInfo(slug=slug, state="unreachable", cloud_state="STOPPED")

    monkeypatch.setattr(db.registry, "probe", stopped_probe)
    stopped = await client.get("/dav/test/info.json")
    assert stopped.status_code == 503
    assert "notebook_stopped" in stopped.text
    assert "retry-after" not in stopped.headers

    # Unreachable or starting database: 503 notebook_unreachable with Retry-After.
    async def unreachable_probe(
        slug: str, *, force: bool = False, include_counts: bool = False
    ) -> DatabaseInfo:
        return DatabaseInfo(slug=slug, state="unreachable", error="ORA-12541")

    monkeypatch.setattr(db.registry, "probe", unreachable_probe)
    unreach = await client.get("/dav/test/info.json")
    assert unreach.status_code == 503
    assert "notebook_unreachable" in unreach.text
    assert unreach.headers.get("retry-after") == "30"
