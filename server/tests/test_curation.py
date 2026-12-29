"""Curation schema, constraints, staleness trigger, projections, and archive roundtrip."""

import asyncio
import json
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import oracledb
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_publish import BASE, body, credential, evidence_fields, finish
from typer.testing import CliRunner

from glm.answer import citations as answer_citations
from glm.answer import prompt as answer_prompt
from glm.answer.service import Answers
from glm.answer.types import Citation, Message, ModelRef
from glm.api.publisher_gate import safe_response
from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.channels import render as channels_render
from glm.cli.main import app as cli_app
from glm.db import migrations
from glm.db.sql import execute, one, rows, transaction
from glm.dto import ChunkInput, SourceCreate, TokenCreate, now
from glm.embed import FakeEmbedder
from glm.ingest.publish_models import Declaration, TextDeclaration
from glm.mcp import render as mcp_render
from glm.mcp.auth import LOCAL
from glm.mcp.tools import Tools
from glm.openai_compat import service as openai_service
from glm.pages import prompt as pages_prompt
from glm.pages.service import alias_map, validate_page_draft
from glm.retrieve.planning import SearchPlanner
from glm.retrieve.types import Chunk as RetrieveChunk
from glm.retrieve.types import Hit, SearchRequest, SourceRef
from glm.store import chat, chunks, ingestion, sources, tokens


async def test_migration_016_constraints_and_trigger(db: Sandbox) -> None:
    async with db.connection() as conn:
        # Re-running migrations is a no-op; replaying 016 DDL blocks is idempotent.
        assert await migrations.migrate(conn) == []
        m016 = next(m for m in migrations.discover() if m.version == 16)
        for sql in m016.statements:
            await execute(conn, sql)
        await conn.commit()

    async with db.connection() as conn, transaction(conn):
        issued = await tokens.create(
            conn, TokenCreate(name="pub", scopes=["ingest"], producer="curator")
        )
        prod = present(
            await one(
                conn,
                "select can_attest from publish_producers where id=:id",
                {"id": issued.record.producer_id},
            )
        )
        assert prod["can_attest"] == 0
        with pytest.raises(oracledb.DatabaseError):
            await execute(
                conn,
                "update publish_producers set can_attest=2 where id=:id",
                {"id": issued.record.producer_id},
            )

        orig = await sources.create(conn, SourceCreate(kind="text", provenance="original"))
        await sources.add_version(
            conn,
            orig.id,
            "Original text",
            [ChunkInput(text_content="Original text", char_start=0, char_end=13)],
            embeddings=await FakeEmbedder().embed_documents(["Original text"]),
        )
        # Check constraint sources_approved_prov_ck rejects approval on original sources.
        with pytest.raises(oracledb.DatabaseError):
            await execute(
                conn,
                """update sources set approved_version=1, approved_at=systimestamp,
                approved_by='user:owner', approved_via='owner' where id=:id""",
                {"id": orig.id},
            )

        note = await sources.create(
            conn, SourceCreate(kind="note", title="Derived note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Version one text",
            [ChunkInput(text_content="Version one text", char_start=0, char_end=16)],
            embeddings=await FakeEmbedder().embed_documents(["Version one text"]),
        )
        # Check constraint sources_approved_via_ck rejects unknown approved_via.
        with pytest.raises(oracledb.DatabaseError):
            await execute(
                conn,
                """update sources set approved_version=1, approved_at=systimestamp,
                approved_by='user:owner', approved_via='magic' where id=:id""",
                {"id": note.id},
            )
        # Check constraint sources_approved_tuple_ck rejects partial approval tuples.
        for partial_sql in (
            "update sources set approved_version=1 where id=:id",
            "update sources set approved_version=1, approved_at=systimestamp where id=:id",
            """update sources set approved_version=1, approved_at=systimestamp,
               approved_by='user:owner' where id=:id""",
            "update sources set approved_via='owner' where id=:id",
        ):
            with pytest.raises(oracledb.DatabaseError):
                await execute(conn, partial_sql, {"id": note.id})

        # Valid approval on current version 1 succeeds and projects through store/API.
        await execute(
            conn,
            """update sources set approved_version=1, approved_at=systimestamp,
            approved_by='user:owner', approved_via='owner' where id=:id""",
            {"id": note.id},
        )
        loaded = present(await sources.get(conn, note.id))
        assert loaded.approved is True
        assert loaded.approval is not None
        assert loaded.approval.version == 1
        assert loaded.approval.by == "user:owner"
        assert loaded.approval.via == "owner"

        version_chunks = await chunks.list_version(conn, note.id, 1)
        assert len(version_chunks) == 1 and version_chunks[0].approved is True

    async with client_for(db) as client:
        src_resp = await client.get(f"/api/v1/notebooks/test/sources/{note.id}", headers=OWNER)
        assert src_resp.status_code == 200
        body = src_resp.json()
        assert body["approved"] is True
        assert body["approval"]["version"] == 1
        assert body["approval"]["by"] == "user:owner"
        assert body["approval"]["via"] == "owner"

        chunk_resp = await client.get(
            f"/api/v1/notebooks/test/chunks/{version_chunks[0].id}", headers=OWNER
        )
        assert chunk_resp.status_code == 200
        cbody = chunk_resp.json()
        assert cbody["source"]["approved"] is True
        assert cbody["source"]["approval"]["version"] == 1

    # Advancing current_version via add_version triggers automatic staleness clearing.
    async with db.connection() as conn, transaction(conn):
        await sources.add_version(
            conn,
            note.id,
            "Version two text",
            [ChunkInput(text_content="Version two text", char_start=0, char_end=16)],
            embeddings=await FakeEmbedder().embed_documents(["Version two text"]),
        )
        raw = present(
            await one(
                conn,
                """select current_version, approved_version, approved_at, approved_by, approved_via
                from sources where id=:id""",
                {"id": note.id},
            )
        )
        assert raw == {
            "current_version": 2,
            "approved_version": None,
            "approved_at": None,
            "approved_by": None,
            "approved_via": None,
        }
        after = present(await sources.get(conn, note.id))
        assert after.approved is False
        assert after.approval is None
        detail = await ingestion.detail(conn, note.id)
        assert detail["approved"] is False
        assert detail["approval"] is None


async def test_curation_archive_roundtrip(
    db: Sandbox,
    target: Sandbox,  # noqa: F811
    tmp_path: Path,
) -> None:
    async with db.connection() as conn, transaction(conn):
        issued = await tokens.create(
            conn, TokenCreate(name="pub", scopes=["ingest"], producer="curator")
        )
        await execute(
            conn,
            "update publish_producers set can_attest=1 where id=:id",
            {"id": issued.record.producer_id},
        )
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Curated note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Approved archive text",
            [ChunkInput(text_content="Approved archive text", char_start=0, char_end=21)],
            embeddings=await FakeEmbedder().embed_documents(["Approved archive text"]),
        )
        await execute(
            conn,
            """update sources set approved_version=1, approved_at=systimestamp,
            approved_by='producer:curator', approved_via='producer' where id=:id""",
            {"id": note.id},
        )

    path = tmp_path / "curation.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=False)
    res = await restore_file(db.registry, "target", path, settings=FAST, with_credentials=True)
    assert res["verification"]["ok"]

    async with target.connection() as conn:
        restored = present(await sources.get(conn, note.id))
        assert restored.approved is True
        assert restored.approval is not None
        assert restored.approval.version == 1
        assert restored.approval.by == "producer:curator"
        assert restored.approval.via == "producer"
        prod = present(
            await one(
                conn,
                "select can_attest from publish_producers where id=:id",
                {"id": issued.record.producer_id},
            )
        )
        assert prod["can_attest"] == 1


async def test_owner_approve_and_unapprove_routes(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        read_tok = await tokens.create(conn, TokenCreate(name="r", scopes=["read"]))
        write_tok = await tokens.create(conn, TokenCreate(name="w", scopes=["read", "write"]))
        pub_tok = await tokens.create(
            conn, TokenCreate(name="p", scopes=["ingest"], producer="curator")
        )
        orig = await sources.create(
            conn, SourceCreate(kind="text", title="Original doc", provenance="original")
        )
        await sources.add_version(
            conn,
            orig.id,
            "Original text v1",
            [ChunkInput(text_content="Original text v1", char_start=0, char_end=16)],
            embeddings=await FakeEmbedder().embed_documents(["Original text v1"]),
        )
        pending = await sources.create(
            conn, SourceCreate(kind="note", title="Pending note", provenance="derived")
        )
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Synthesis note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Synthesis v1",
            [ChunkInput(text_content="Synthesis v1", char_start=0, char_end=12)],
            embeddings=await FakeEmbedder().embed_documents(["Synthesis v1"]),
        )
        deleted = await sources.create(
            conn, SourceCreate(kind="note", title="Deleted note", provenance="derived")
        )
        await sources.add_version(
            conn,
            deleted.id,
            "Deleted v1",
            [ChunkInput(text_content="Deleted v1", char_start=0, char_end=10)],
            embeddings=await FakeEmbedder().embed_documents(["Deleted v1"]),
        )
        await sources.soft_delete(conn, deleted.id)

    url = f"/api/v1/notebooks/test/sources/{note.id}/approve"
    async with client_for(db) as client:
        # Unauthenticated / bogus token -> 401 unauthorized.
        for bad in ({}, {"Authorization": "Bearer not-a-real-token"}):
            r = await client.post(url, headers=bad, json={"version": 1})
            assert r.status_code == 401 and r.json()["code"] == "unauthorized"
            d = await client.delete(url, headers=bad)
            assert d.status_code == 401 and d.json()["code"] == "unauthorized"

        # Non-owner notebook tokens (read, write) -> 401 unauthorized; publisher glmi_ -> 403.
        for tok in (read_tok.token, write_tok.token):
            headers = {"Authorization": f"Bearer {tok}"}
            r = await client.post(url, headers=headers, json={"version": 1})
            assert r.status_code == 401 and r.json()["code"] == "unauthorized"
            d = await client.delete(url, headers=headers)
            assert d.status_code == 401 and d.json()["code"] == "unauthorized"
        pub_headers = {"Authorization": f"Bearer {pub_tok.token}"}
        r_pub = await client.post(url, headers=pub_headers, json={"version": 1})
        assert r_pub.status_code == 403 and r_pub.json()["code"] == "insufficient_scope"
        d_pub = await client.delete(url, headers=pub_headers)
        assert d_pub.status_code == 403 and d_pub.json()["code"] == "insufficient_scope"

        # Missing or deleted source -> 404 source_not_found.
        for missing_id in ("01K00000000000000000000000", deleted.id):
            m_url = f"/api/v1/notebooks/test/sources/{missing_id}/approve"
            r = await client.post(m_url, headers=OWNER, json={"version": 1})
            assert r.status_code == 404 and r.json()["code"] == "source_not_found"
            d = await client.delete(m_url, headers=OWNER)
            assert d.status_code == 404 and d.json()["code"] == "source_not_found"

        # Original source -> 409 source_not_derived.
        r_orig = await client.post(
            f"/api/v1/notebooks/test/sources/{orig.id}/approve",
            headers=OWNER,
            json={"version": 1},
        )
        assert r_orig.status_code == 409 and r_orig.json()["code"] == "source_not_derived"

        # Pending source or stale/future version -> 409 version_not_current.
        r_pend = await client.post(
            f"/api/v1/notebooks/test/sources/{pending.id}/approve",
            headers=OWNER,
            json={"version": 1},
        )
        assert r_pend.status_code == 409 and r_pend.json()["code"] == "version_not_current"
        r_wrong = await client.post(url, headers=OWNER, json={"version": 2})
        assert r_wrong.status_code == 409 and r_wrong.json()["code"] == "version_not_current"

        # Owner approval succeeds and writes exactly one source.approve audit row.
        r_ok = await client.post(url, headers=OWNER, json={"version": 1})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["approved"] is True
        assert body["approval"] == {
            "version": 1,
            "at": body["approval"]["at"],
            "by": "user:owner",
            "via": "owner",
        }
        # Idempotent re-approval does not write a second audit row or change timestamp.
        r_again = await client.post(url, headers=OWNER, json={"version": 1})
        assert r_again.status_code == 200
        assert r_again.json()["approval"] == body["approval"]

        async with db.connection() as conn:
            approvals = await rows(
                conn,
                "select action, target_id, detail from audit_log where action='source.approve'",
            )
            assert len(approvals) == 1
            assert approvals[0]["target_id"] == note.id
            assert approvals[0]["detail"]["version"] == 1
            assert approvals[0]["detail"]["via"] == "owner"

        # Owner withdrawal succeeds and writes one source.unapprove audit row; idempotent on repeat.
        d_ok = await client.delete(url, headers=OWNER)
        assert d_ok.status_code == 200
        assert d_ok.json()["approved"] is False
        assert d_ok.json()["approval"] is None

        d_again = await client.delete(url, headers=OWNER)
        assert d_again.status_code == 200
        assert d_again.json()["approved"] is False

        async with db.connection() as conn:
            unapprovals = await rows(
                conn,
                "select action, target_id, detail from audit_log where action='source.unapprove'",
            )
            assert len(unapprovals) == 1
            assert unapprovals[0]["target_id"] == note.id
            assert unapprovals[0]["detail"]["version"] == 1
            assert unapprovals[0]["detail"]["via"] == "owner"


async def test_retrieval_curation_combinations_and_defaults(db: Sandbox) -> None:
    embedder = FakeEmbedder()
    async with db.connection() as conn, transaction(conn):
        orig = await sources.create(
            conn,
            SourceCreate(
                kind="text",
                title="Original Paper",
                provenance="original",
                metadata={"han_ratio": 0.0},
            ),
        )
        orig_text = "quasar spectrum observation alpha"
        await sources.add_version(
            conn,
            orig.id,
            orig_text,
            [ChunkInput(text_content=orig_text, char_start=0, char_end=len(orig_text))],
            embeddings=await embedder.embed_documents([orig_text]),
        )

        curated = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title="Curated Digest",
                provenance="derived",
                metadata={"han_ratio": 0.8},
            ),
        )
        curated_text = "quasar spectrum observation beta 臺灣天文觀測"
        await sources.add_version(
            conn,
            curated.id,
            curated_text,
            [ChunkInput(text_content=curated_text, char_start=0, char_end=len(curated_text))],
            embeddings=await embedder.embed_documents([curated_text]),
        )
        await sources.set_approval(conn, curated.id, 1, "user:owner", "owner")

        unapproved = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                title="Draft Scratch",
                provenance="derived",
                metadata={"han_ratio": 0.0},
            ),
        )
        unapproved_text = "quasar spectrum observation gamma"
        await sources.add_version(
            conn,
            unapproved.id,
            unapproved_text,
            [ChunkInput(text_content=unapproved_text, char_start=0, char_end=len(unapproved_text))],
            embeddings=await embedder.embed_documents([unapproved_text]),
        )

    answers = Answers(db.registry)
    for mode in ("vector", "text", "hybrid"):
        for inc_derived, inc_curated, expected_ids in (
            (True, False, {orig.id, curated.id, unapproved.id}),
            (True, True, {orig.id, curated.id, unapproved.id}),
            (False, True, {orig.id, curated.id}),
            (False, False, {orig.id}),
        ):
            res = await answers.search(
                db.slug,
                SearchRequest(
                    query="quasar spectrum observation",
                    mode=mode,
                    include_derived=inc_derived,
                    include_curated=inc_curated,
                ),
            )
            found_ids = {h.source.id for h in res.hits}
            assert found_ids == expected_ids, (mode, inc_derived, inc_curated, found_ids)
            for h in res.hits:
                expected_approved = h.source.id == curated.id
                assert h.source.approved is expected_approved
                assert h.chunk.approved is expected_approved

    # Language-detection cache key in SearchPlanner includes include_curated.
    planner = SearchPlanner(db.registry)
    # English query: original is English-only, curated note has Chinese characters.
    req_orig_only = SearchRequest(
        query="quasar spectrum", include_derived=False, include_curated=False
    )
    req_with_curated = SearchRequest(
        query="quasar spectrum", include_derived=False, include_curated=True
    )
    assert await planner.needs_translation(db.slug, req_orig_only) is False
    assert await planner.needs_translation(db.slug, req_with_curated) is True

    # HTTP search defaults: single-notebook defaults to include_derived=True, include_curated=False;
    # federated /api/v1/search defaults to include_derived=False, include_curated=True.
    async with client_for(db) as client:
        nb_search = await client.post(
            "/api/v1/notebooks/test/search",
            headers=OWNER,
            json={"query": "quasar spectrum observation"},
        )
        assert nb_search.status_code == 200
        assert {h["source"]["id"] for h in nb_search.json()["hits"]} == {
            orig.id,
            curated.id,
            unapproved.id,
        }

        fed_default = await client.post(
            "/api/v1/search",
            headers=OWNER,
            json={"query": "quasar spectrum observation"},
        )
        assert fed_default.status_code == 200
        assert {item["hit"]["source"]["id"] for item in fed_default.json()["items"]} == {
            orig.id,
            curated.id,
        }

        fed_orig_only = await client.post(
            "/api/v1/search",
            headers=OWNER,
            json={
                "query": "quasar spectrum observation",
                "include_derived": False,
                "include_curated": False,
            },
        )
        assert fed_orig_only.status_code == 200
        assert {item["hit"]["source"]["id"] for item in fed_orig_only.json()["items"]} == {orig.id}

    # MCP search and search_notebooks defaults: include_derived=False, include_curated=True.
    tools = Tools(answers, {"test": LOCAL})

    async def noop(_: str) -> None:
        return None

    mcp_search = await tools.call(
        "search", "test", {"query": "quasar spectrum observation"}, "test", noop
    )
    assert {p["source_id"] for p in mcp_search["passages"]} == {orig.id, curated.id}
    by_src = {p["source_id"]: p for p in mcp_search["passages"]}
    assert by_src[orig.id]["approved"] is False
    assert by_src[curated.id]["approved"] is True

    mcp_fed = await tools.search_notebooks({"query": "quasar spectrum observation"})
    assert {item["hit"]["source"]["id"] for item in mcp_fed["items"]} == {orig.id, curated.id}


def _make_hit(
    source_id: str,
    title: str,
    provenance: str,
    approved: bool,
    text: str,
) -> Hit:
    return Hit(
        chunk=RetrieveChunk(
            id=f"01K1{source_id[4:]}",
            source_id=source_id,
            version=1,
            ordinal=0,
            is_current=True,
            approved=approved,
            text=text,
            char_start=0,
            char_end=len(text),
        ),
        source=SourceRef(
            id=source_id,
            title=title,
            kind="note" if provenance == "derived" else "text",
            provenance=provenance,  # type: ignore[arg-type]
            approved=approved,
        ),
        score=1.0,
        passage_text=text,
    )


async def test_support_label_notices_markers_and_prompt(db: Sandbox) -> None:
    hit_orig = _make_hit(
        "01K00000000000000000000001",
        "Primary Lab Log",
        "original",
        False,
        "The critical temperature measured in the lab is 92 Kelvin.",
    )
    hit_curated = _make_hit(
        "01K00000000000000000000002",
        "Approved Synthesis",
        "derived",
        True,
        "The curated review concludes the transition occurs at 92 Kelvin.",
    )
    hit_derived = _make_hit(
        "01K00000000000000000000003",
        "Unapproved Scratch",
        "derived",
        False,
        "A draft note speculating that the transition is around 92 Kelvin.",
    )
    passages = [hit_orig, hit_curated, hit_derived]

    # Prompt payload and system instructions (C7).
    payload_obj = answer_prompt._passage_payload(1, hit_orig)
    assert payload_obj["provenance"] == "ORIGINAL" and payload_obj["approved"] is False
    payload_cur = answer_prompt._passage_payload(2, hit_curated)
    assert payload_cur["provenance"] == "DERIVED" and payload_cur["approved"] is True
    payload_der = answer_prompt._passage_payload(3, hit_derived)
    assert payload_der["provenance"] == "DERIVED" and payload_der["approved"] is False
    assert '"approved": true' in answer_prompt.SYSTEM
    assert '"approved": false' in answer_prompt.SYSTEM
    assert '"approved": true' in pages_prompt.SYSTEM

    def _msg(content: str) -> Message:
        return Message(
            id="01K00000000000000000000010",
            thread_id="01K00000000000000000000011",
            role="assistant",
            content=content,
            status="completed",
            created_at=now(),
        )

    # 1. Original-backed answer -> evidence='grounded', support='original', no notice.
    m_orig = _msg("The critical temperature measured in the lab is 92 Kelvin [1].")
    answer_citations.validate(m_orig, passages, {"evidence": "grounded"}, False)
    assert m_orig.evidence == "grounded"
    assert m_orig.support == "original"
    assert "approved notes" not in m_orig.content
    assert "derived support" not in m_orig.content
    assert m_orig.citations[0].approved is False

    # 2. Curated-only answer (EN & ZH) -> evidence='none', gap_code='insufficient_evidence',
    # support='curated', curated notice appended.
    m_cur_en = _msg("The transition occurs at 92 Kelvin [2].")
    answer_citations.validate(m_cur_en, passages, {"evidence": "grounded"}, False)
    assert m_cur_en.evidence == "none"
    assert m_cur_en.gap_code == "insufficient_evidence"
    assert m_cur_en.support == "curated"
    assert m_cur_en.citations[0].approved is True
    assert m_cur_en.content.endswith(
        "This answer is supported only by approved notes, with no original source evidence."
    )

    m_cur_zh = _msg("轉變溫度為 92 Kelvin [2]。")
    answer_citations.validate(m_cur_zh, passages, {"evidence": "grounded"}, True)
    assert m_cur_zh.evidence == "none"
    assert m_cur_zh.support == "curated"
    assert m_cur_zh.content.endswith("這個回答只有已核可的筆記支持，尚無原始來源佐證。")

    # 3. Unapproved-derived-only answer (EN & ZH) -> support='derived', derived notice appended.
    m_der_en = _msg("The transition is around 92 Kelvin [3].")
    answer_citations.validate(m_der_en, passages, {"evidence": "grounded"}, False)
    assert m_der_en.evidence == "none"
    assert m_der_en.gap_code == "insufficient_evidence"
    assert m_der_en.support == "derived"
    assert m_der_en.citations[0].approved is False
    assert m_der_en.content.endswith(
        "This answer has only derived support, with no original source evidence."
    )

    m_der_zh = _msg("轉變溫度約為 92 Kelvin [3]。")
    answer_citations.validate(m_der_zh, passages, {"evidence": "grounded"}, True)
    assert m_der_zh.support == "derived"
    assert m_der_zh.content.endswith("這個回答只有衍生內容支持，尚無原始來源佐證。")

    # 4. Mixed original + curated -> support='original', no derived/curated notice.
    m_mix_orig = _msg("The critical temperature measured in the lab is 92 Kelvin [1][2].")
    answer_citations.validate(m_mix_orig, passages, {"evidence": "grounded"}, False)
    assert m_mix_orig.support == "original"
    assert "approved notes" not in m_mix_orig.content
    assert "derived support" not in m_mix_orig.content

    # 5. Mixed curated + unapproved derived -> support='curated', curated notice appended.
    m_mix_cur = _msg("The transition occurs at 92 Kelvin [2][3].")
    answer_citations.validate(m_mix_cur, passages, {"evidence": "grounded"}, False)
    assert m_mix_cur.support == "curated"
    assert m_mix_cur.content.endswith(
        "This answer is supported only by approved notes, with no original source evidence."
    )

    # 6. No-citation answer and incomplete answer -> support is None and omitted on wire.
    m_none = _msg("No citations were used.")
    answer_citations.validate(m_none, passages, {"evidence": "none"}, False)
    assert m_none.support is None
    assert "support" not in m_none.model_dump(mode="json")

    m_inc = _msg("Stopped mid-stream [2]")
    answer_citations.validate(m_inc, passages, {}, False, complete=False)
    assert m_inc.support is None

    # 7. Persistence via chat.finish + chat.get_message: support is computed, not stored.
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="note", title="Approved Synthesis", provenance="derived")
        )
        text = hit_curated.chunk.text
        await sources.add_version(
            conn, source.id, text, [ChunkInput(text_content=text, char_start=0, char_end=len(text))]
        )
        await sources.set_approval(conn, source.id, 1, "user:owner", "owner")
        chunk = (await chunks.list_version(conn, source.id, 1))[0]
        thread = await chat.create_thread(conn, "Support test")
        _, stored_msg = await chat.start_exchange(
            conn,
            thread.id,
            "What is the temperature?",
            ModelRef(profile="fake", provider="fake", model="fake"),
        )
        stored_msg.content = m_cur_en.content
        stored_msg.status = "completed"
        stored_msg.evidence = m_cur_en.evidence
        stored_msg.support = m_cur_en.support
        stored_msg.gap = m_cur_en.gap
        stored_msg.gap_code = m_cur_en.gap_code
        stored_msg.citations = [
            m_cur_en.citations[0].model_copy(update={"source_id": source.id, "chunk_id": chunk.id})
        ]
        await chat.finish(conn, stored_msg, {})

        raw_meta = present(
            await one(conn, "select metadata from messages where id=:id", {"id": stored_msg.id})
        )["metadata"]
        assert "support" not in raw_meta

        reloaded = await chat.get_message(conn, stored_msg.id)
        assert reloaded.support == "curated"
        assert reloaded.citations[0].approved is True
        assert reloaded.model_dump(mode="json")["support"] == "curated"

    # 8. Surface markers: MCP, Channels, OpenAI-compat, and Pages.
    assert (
        mcp_render._derived({"provenance": "derived", "approved": True})
        == " [CURATED: approved note, model-written, not independent evidence]"
    )
    assert (
        mcp_render._derived({"provenance": "derived", "approved": False})
        == " [DERIVED: model-written, not evidence]"
    )
    assert mcp_render._derived({"provenance": "original", "approved": False}) == ""

    ch_en = channels_render.answer(m_cur_en, "test", "en", None)
    assert "· Approved note" in ch_en
    ch_zh = channels_render.answer(m_cur_zh, "test", "zh-Hant", None)
    assert "· 已核可筆記" in ch_zh
    ch_der = channels_render.answer(m_der_en, "test", "en", None)
    assert "· Derived" in ch_der

    oai_cur = openai_service.public_message(m_cur_en, "test")
    assert "(curated)" in oai_cur["content"]
    assert oai_cur["glm_support"] == "curated"
    oai_der = openai_service.public_message(m_der_en, "test")
    assert "(derived)" in oai_der["content"]
    assert oai_der["glm_support"] == "derived"

    # Pages alias_map and validate_page_draft propagate approved and compute support.
    aliases = alias_map(passages)
    assert aliases["P1"]["approved"] is False
    assert aliases["P2"]["approved"] is True
    assert aliases["P3"]["approved"] is False
    page_msg = _msg("")
    validate_page_draft(
        page_msg,
        "The transition occurs at 92 Kelvin [[P2]].",
        {"P2": aliases["P2"]},
        passages,
        {"evidence": "none", "gap": "No original"},
        False,
    )
    assert page_msg.support == "curated"
    assert page_msg.citations[0].approved is True


async def test_producer_attestation_capability_and_gate(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test category 6: producer capability P1 + P2, CLI, audit log, and PublisherGate."""
    headers = await credential(db)
    async with db.connection() as conn, transaction(conn):
        writer = await tokens.create(conn, TokenCreate(name="writer", scopes=["read", "write"]))
    writer_headers = {"Authorization": f"Bearer {writer.token}"}

    async with client_for(db) as client:
        # 1. Default can_attest is False; GET /publish/producer returns
        # {"name", "can_attest", "restore_id"} with Cache-Control: no-store.
        resp = await client.get(f"{BASE}/producer", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {"name": "curator", "can_attest": False, "restore_id": None}

        # Non-GET methods on /publish/producer are rejected by PublisherGate with 403.
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            bad = await client.request(method, f"{BASE}/producer", headers=headers)
            assert bad.status_code == 403
            assert bad.json()["code"] == "insufficient_scope"

        # Non-publisher tokens on GET /publish/producer are rejected with 401.
        for bad_hdr in (OWNER, writer_headers):
            unauth = await client.get(f"{BASE}/producer", headers=bad_hdr)
            assert unauth.status_code == 401

        # 2. PATCH /producers/{producer} requires owner authority; empty body is 422.
        forbid = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=writer_headers,
            json={"can_attest": True},
        )
        assert forbid.status_code == 401
        assert forbid.json()["code"] == "unauthorized"

        empty = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={},
        )
        assert empty.status_code == 422
        empty_body = empty.json()
        assert empty_body["code"] == "validation_error"
        assert empty_body["title"] == "Validation error"
        assert "ValueError" not in empty.text
        assert "Value error" not in empty.text
        assert "Supply at least one" not in empty.text

        # 3. Grant can_attest via PATCH; repeat same value does not write duplicate audit row.
        grant = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        assert grant.status_code == 204, grant.text
        grant_again = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        assert grant_again.status_code == 204

        resp2 = await client.get(f"{BASE}/producer", headers=headers)
        assert resp2.status_code == 200
        assert resp2.json() == {"name": "curator", "can_attest": True, "restore_id": None}

        # Combined max_stored_mb + can_attest=False updates both and writes both audit rows.
        both = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"max_stored_mb": 4, "can_attest": False},
        )
        assert both.status_code == 204, both.text
        resp3 = await client.get(f"{BASE}/producer", headers=headers)
        assert resp3.json() == {"name": "curator", "can_attest": False, "restore_id": None}

    # 4. CLI: glm producer attest <slug> <producer> --allow | --revoke
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    runner = CliRunner()
    bad_cli_both = await asyncio.to_thread(
        runner.invoke, cli_app, ["producer", "attest", "test", "curator", "--allow", "--revoke"]
    )
    assert bad_cli_both.exit_code != 0
    bad_cli_none = await asyncio.to_thread(
        runner.invoke, cli_app, ["producer", "attest", "test", "curator"]
    )
    assert bad_cli_none.exit_code != 0

    allow_cli = await asyncio.to_thread(
        runner.invoke, cli_app, ["producer", "attest", "test", "curator", "--allow"]
    )
    assert allow_cli.exit_code == 0, allow_cli.output
    async with client_for(db) as client:
        assert (await client.get(f"{BASE}/producer", headers=headers)).json()["can_attest"] is True

    revoke_cli = await asyncio.to_thread(
        runner.invoke, cli_app, ["producer", "attest", "test", "curator", "--revoke"]
    )
    assert revoke_cli.exit_code == 0, revoke_cli.output
    async with client_for(db) as client:
        assert (await client.get(f"{BASE}/producer", headers=headers)).json()["can_attest"] is False

    # 5. Verify audit_log rows for publish.attest (True -> False -> True -> False = 4 changes).
    async with db.connection() as conn:
        audits = await rows(
            conn,
            "select actor, action, target_kind, detail from audit_log "
            "where action='publish.attest' order by id",
        )
    assert len(audits) == 4
    assert [a["detail"]["can_attest"] for a in audits] == [True, False, True, False]
    assert audits[2]["actor"] == "user:cli"
    assert audits[3]["actor"] == "user:cli"

    # 6. Verify safe_response allowlist for ProducerInfo vs extra keys or non-bool can_attest.
    ok_resp = safe_response(200, {"name": "curator", "can_attest": True, "restore_id": None})
    assert ok_resp.status_code == 200
    ok_ulid_resp = safe_response(
        200,
        {"name": "curator", "can_attest": True, "restore_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV"},
    )
    assert ok_ulid_resp.status_code == 200
    bad_ulid_resp = safe_response(
        200,
        {"name": "curator", "can_attest": True, "restore_id": "not-a-ulid"},
    )
    assert bad_ulid_resp.status_code == 503
    extra_key_resp = safe_response(
        200, {"name": "curator", "can_attest": True, "restore_id": None, "source_id": "leak"}
    )
    assert extra_key_resp.status_code == 503
    non_bool_resp = safe_response(200, {"name": "curator", "can_attest": 1, "restore_id": None})
    assert non_bool_resp.status_code == 503


async def test_producer_declaration_fingerprint_and_rejections(db: Sandbox) -> None:
    """Test category 7: producer declaration P3, fingerprint compatibility, and rejections."""
    # 1. Unit check: approved=False and omitted approved produce identical stored/fingerprint.
    d_omitted = Declaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
    )
    d_false = Declaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
        approved=False,
    )
    d_true = Declaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
        approved=True,
    )
    sha = "a" * 64
    assert "approved" not in d_omitted.stored("file")
    assert d_omitted.stored("file") == d_false.stored("file")
    assert d_omitted.fingerprint("file", sha) == d_false.fingerprint("file", sha)
    assert d_true.stored("file")["approved"] is True
    assert d_true.fingerprint("file", sha) != d_omitted.fingerprint("file", sha)

    t_omitted = TextDeclaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
        text="hello",
    )
    t_false = TextDeclaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
        text="hello",
        approved=False,
    )
    t_true = TextDeclaration(
        expected_version=None,
        provenance="derived",
        title="Note",
        media_type="text/markdown",
        text="hello",
        approved=True,
    )
    assert "approved" not in t_omitted.stored("text")
    assert t_omitted.stored("text") == t_false.stored("text")
    assert t_omitted.fingerprint("text", sha) == t_false.fingerprint("text", sha)
    assert t_true.stored("text")["approved"] is True
    assert t_true.fingerprint("text", sha) != t_omitted.fingerprint("text", sha)

    headers = await credential(db)
    async with client_for(db) as client:
        # 2. approved: true with provenance='original' -> 422 publish_approval_invalid
        orig_att = await client.put(
            f"{BASE}/documents/orig-doc",
            headers=headers,
            json=body(provenance="original", approved=True),
        )
        assert orig_att.status_code == 422, orig_att.text
        assert orig_att.json()["code"] == "publish_approval_invalid"

        # Multipart with provenance='original', approved=True -> 422 publish_approval_invalid
        mp_desc = {
            "expected_version": None,
            "provenance": "original",
            "title": "Multipart orig",
            "media_type": "text/plain",
            "approved": True,
        }
        orig_mp = await client.put(
            f"{BASE}/documents/orig-mp",
            headers=headers,
            files={
                "document": (None, json.dumps(mp_desc), "application/json"),
                "file": ("orig.txt", b"original text", "text/plain"),
            },
        )
        assert orig_mp.status_code == 422, orig_mp.text
        assert orig_mp.json()["code"] == "publish_approval_invalid"

        # 3. approved: true on derived when can_attest=0 -> 403 publish_attestation_forbidden
        forbid = await client.put(
            f"{BASE}/documents/der-doc",
            headers=headers,
            json=body(provenance="derived", approved=True),
        )
        assert forbid.status_code == 403, forbid.text
        assert forbid.json()["code"] == "publish_attestation_forbidden"

        # 4. Publish derived without approved -> 202; replay with approved=False -> same receipt.
        first = await client.put(
            f"{BASE}/documents/der-doc",
            headers=headers,
            json=body(provenance="derived"),
        )
        assert first.status_code == 202, first.text
        first_json = first.json()
        assert set(first_json) == {"receipt", "version", "accepted"}
        assert first_json["version"] == 1

        replay_false = await client.put(
            f"{BASE}/documents/der-doc",
            headers=headers,
            json=body(provenance="derived", approved=False),
        )
        assert replay_false.status_code == 202
        assert replay_false.json() == first_json

        await finish(db, first_json["receipt"])
        status_resp = await client.get(f"{BASE}/documents/der-doc", headers=headers)
        assert set(status_resp.json()) == {
            "receipt",
            "version",
            "state",
            "failure",
            "approved",
            *evidence_fields(),
        }
        assert status_resp.json()["state"] == "ready"

        # 5. Grant can_attest; sending same text with approved=True and expected_version=1
        # has a new fingerprint, so it is accepted as revision 2 (not replayed as a no-op).
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        second = await client.put(
            f"{BASE}/documents/der-doc",
            headers=headers,
            json=body(1, provenance="derived", approved=True),
        )
        assert second.status_code == 202, second.text
        assert second.json()["version"] == 2
        assert second.json()["receipt"] != first_json["receipt"]


async def test_applying_revision_p4_and_midflight_revocation(db: Sandbox) -> None:
    """Test categories 8 & 9: P4 approval transitions and mid-flight capability revocation."""
    headers = await credential(db)
    text_v1 = "Curated synthesis version one about superconducting quantum interference."
    text_v2 = "Curated synthesis version two with updated fluxonium coherence data."
    text_v3 = "Curated synthesis version three after owner approval."

    async with client_for(db) as client:
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )

        # 1. Attesting new revision approves at v=1 with via='producer', by='producer:curator'.
        r1 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(None, text_v1, provenance="derived", approved=True),
            )
        ).json()
        sid = await finish(db, r1["receipt"])
        s1 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s1["current_version"] == 1
        assert s1["approved"] is True
        assert s1["approval"]["version"] == 1
        assert s1["approval"]["via"] == "producer"
        assert s1["approval"]["by"] == "producer:curator"

        # 2. Publishing without approved when approved_via='producer' and text is unchanged
        # clears approval while keeping source version at 1!
        r2 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(1, text_v1, provenance="derived", approved=False),
            )
        ).json()
        assert r2["version"] == 2
        await finish(db, r2["receipt"])
        s2 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s2["current_version"] == 1
        assert s2["approved"] is False
        assert s2["approval"] is None

        # 3. Attesting when text is unchanged (add_version reuses v=1) approves v=1 in place
        # without creating source version 2.
        r3 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(2, text_v1, provenance="derived", approved=True),
            )
        ).json()
        assert r3["version"] == 3
        await finish(db, r3["receipt"])
        s3 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s3["current_version"] == 1
        assert s3["approved"] is True
        assert s3["approval"]["version"] == 1
        assert s3["approval"]["via"] == "producer"

        # 4. Owner POST /approve on an already producer-attested version changes nothing:
        # no column changes, updated_at does not change, and no audit row is written.
        noop_app = await client.post(
            f"/api/v1/notebooks/test/sources/{sid}/approve",
            headers=OWNER,
            json={"version": 1},
        )
        assert noop_app.status_code == 200
        noop_body = noop_app.json()
        assert noop_body["approval"] == s3["approval"]
        assert noop_body["updated_at"] == s3["updated_at"]

        # To replace the producer's attestation with the owner's own approval, the owner
        # withdraws the attestation and then approves.
        own_unapp = await client.delete(
            f"/api/v1/notebooks/test/sources/{sid}/approve",
            headers=OWNER,
        )
        assert own_unapp.status_code == 200
        assert own_unapp.json()["approved"] is False

        own_app = await client.post(
            f"/api/v1/notebooks/test/sources/{sid}/approve",
            headers=OWNER,
            json={"version": 1},
        )
        assert own_app.status_code == 200
        assert own_app.json()["approval"]["via"] == "owner"
        assert own_app.json()["approval"]["by"] == "user:owner"

        # 5. Publishing WITHOUT approved when approved_via='owner' and text is unchanged (v=1)
        # preserves the owner's approval!
        r4 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(3, text_v1, provenance="derived", approved=False),
            )
        ).json()
        assert r4["version"] == 4
        await finish(db, r4["receipt"])
        s4 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s4["current_version"] == 1
        assert s4["approved"] is True
        assert s4["approval"]["version"] == 1
        assert s4["approval"]["via"] == "owner"
        assert s4["approval"]["by"] == "user:owner"

        # 6. Publishing WITH approved=True when approved_via='owner' and text is unchanged (v=1)
        # leaves via='owner' intact and writes no duplicate source.approve audit row.
        r5 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(4, text_v1, provenance="derived", approved=True),
            )
        ).json()
        assert r5["version"] == 5
        await finish(db, r5["receipt"])
        s5 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s5["current_version"] == 1
        assert s5["approved"] is True
        assert s5["approval"]["version"] == 1
        assert s5["approval"]["via"] == "owner"
        assert s5["approval"]["by"] == "user:owner"

        # 7. Publishing WITHOUT approved when approved_via='owner' and text CHANGES (v=2 != 1)
        # clears approval and audits source.unapprove.
        r6 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(5, text_v2, provenance="derived", approved=False),
            )
        ).json()
        assert r6["version"] == 6
        await finish(db, r6["receipt"])
        s6 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s6["current_version"] == 2
        assert s6["approved"] is False
        assert s6["approval"] is None

        # 8. Attest v=2, then test Category 9 (mid-flight revocation):
        # Producer submits r8 with approved=True while can_attest=True;
        # Owner revokes can_attest=False BEFORE worker runs finish();
        # Worker runs -> treated as not attesting -> previous producer approval is cleared,
        # and publish.attestation_revoked + source.unapprove are audited!
        r7 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(6, text_v2, provenance="derived", approved=True),
            )
        ).json()
        await finish(db, r7["receipt"])
        s7 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s7["approved"] is True and s7["approval"]["via"] == "producer"

        r8 = (
            await client.put(
                f"{BASE}/documents/note-a",
                headers=headers,
                json=body(7, text_v3, provenance="derived", approved=True),
            )
        ).json()
        # Revoke capability while r8 is still queued in the job queue!
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": False},
        )
        await finish(db, r8["receipt"])
        s8 = (await client.get(f"/api/v1/notebooks/test/sources/{sid}", headers=OWNER)).json()
        assert s8["current_version"] == 3
        assert s8["approved"] is False
        assert s8["approval"] is None

    async with db.connection() as conn:
        revoked_audits = await rows(
            conn,
            "select action, target_kind, detail from audit_log "
            "where action='publish.attestation_revoked'",
        )
        assert len(revoked_audits) == 1
        assert revoked_audits[0]["detail"] == {
            "producer": "curator",
            "producer_id": revoked_audits[0]["detail"]["producer_id"],
            "doc_key": "note-a",
            "receipt": r8["receipt"],
            "version": 8,
        }
        source_audits = await rows(
            conn,
            "select actor, action, detail from audit_log "
            "where target_kind='source' and target_id=:id order by id",
            {"id": sid},
        )
    # Expected source audit history:
    # r1 -> source.approve (producer, v=1)
    # r2 -> source.unapprove (producer, v=1)
    # r3 -> source.approve (producer, v=1)
    # owner noop approve -> no audit row
    # owner withdraw -> source.unapprove (owner, v=1)
    # owner approve -> source.approve (owner, v=1)
    # r4 -> no change (owner v=1 preserved)
    # r5 -> no change (already approved at v=1 by owner)
    # r6 -> source.unapprove (producer, v=1, via=owner)
    # r7 -> source.approve (producer, v=2)
    # r8 -> source.unapprove (producer, v=2, via=producer)
    assert [(a["action"], a["actor"], a["detail"]["version"]) for a in source_audits] == [
        ("source.approve", "producer:curator", 1),
        ("source.unapprove", "producer:curator", 1),
        ("source.approve", "producer:curator", 1),
        ("source.unapprove", "user:owner", 1),
        ("source.approve", "user:owner", 1),
        ("source.unapprove", "producer:curator", 1),
        ("source.approve", "producer:curator", 2),
        ("source.unapprove", "producer:curator", 2),
    ]


async def test_end_to_end_producer_attestation_search_and_answer(db: Sandbox) -> None:
    """Test category 10: end-to-end producer attestation -> search -> MCP -> answer -> withdraw."""
    headers = await credential(db)
    note_text = "The topological gap of the synthetic kitaev chain is 42 microelectronvolts."

    async with client_for(db) as client:
        # 1. Grant can_attest to producer 'curator' and publish derived note with approved=True.
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        pub1 = await client.put(
            f"{BASE}/documents/kitaev-note",
            headers=headers,
            json=body(
                None,
                note_text,
                title="Kitaev Curated Note",
                provenance="derived",
                approved=True,
            ),
        )
        assert pub1.status_code == 202, pub1.text
        sid = await finish(db, pub1.json()["receipt"])

        # 2. Federated POST /api/v1/search under default parameters (include_derived=false,
        # include_curated=true) returns the attested note with approved=True.
        fed_resp = await client.post(
            "/api/v1/search",
            headers=OWNER,
            json={"query": "topological gap kitaev chain 42"},
        )
        assert fed_resp.status_code == 200, fed_resp.text
        fed_items = fed_resp.json()["items"]
        assert len(fed_items) == 1
        assert fed_items[0]["hit"]["chunk"]["source_id"] == sid
        assert fed_items[0]["hit"]["source"]["provenance"] == "derived"
        assert fed_items[0]["hit"]["chunk"]["approved"] is True
        assert fed_items[0]["hit"]["source"]["approved"] is True

        # 3. MCP search and search_notebooks under default parameters return the attested note
        # with [CURATED: approved note, model-written, not independent evidence].
        answers = Answers(db.registry)
        tools = Tools(answers, {"test": LOCAL})

        async def noop(_: str) -> None:
            return None

        mcp_single = await tools.call(
            "search", "test", {"query": "topological gap kitaev chain 42"}, "test", noop
        )
        assert len(mcp_single["passages"]) == 1
        assert mcp_single["passages"][0]["approved"] is True
        mcp_single_text = mcp_render.search(mcp_single)
        assert (
            "[CURATED: approved note, model-written, not independent evidence]" in mcp_single_text
        )

        mcp_fed = await tools.search_notebooks({"query": "topological gap kitaev chain 42"})
        assert len(mcp_fed["items"]) == 1
        assert mcp_fed["items"][0]["hit"]["chunk"]["approved"] is True
        mcp_fed_text = mcp_render.search_notebooks(mcp_fed)
        assert "[CURATED: approved note, model-written, not independent evidence]" in mcp_fed_text

        # 4. Answer citing only that curated note has evidence='none', support='curated',
        # and the curated notice.
        search_res = await answers.search(
            "test", SearchRequest(query="topological gap kitaev chain 42")
        )
        passages = search_res.hits
        assert len(passages) == 1
        assert passages[0].chunk.approved is True
        msg = Message(
            id="01K00000000000000000000099",
            thread_id="01K00000000000000000000098",
            role="assistant",
            content=(
                "The topological gap of the synthetic kitaev chain is 42 microelectronvolts [1]."
            ),
            status="completed",
            created_at=now(),
        )
        answer_citations.validate(msg, passages, {"evidence": "grounded"}, False)
        assert msg.evidence == "none"
        assert msg.support == "curated"
        assert msg.citations[0].approved is True
        assert msg.content.endswith(
            "This answer is supported only by approved notes, with no original source evidence."
        )

        # 5. Producer re-publishes without approved -> worker ingests -> note disappears from
        # default agent search (POST /api/v1/search and MCP search).
        pub2 = await client.put(
            f"{BASE}/documents/kitaev-note",
            headers=headers,
            json=body(
                1,
                note_text,
                title="Kitaev Curated Note",
                provenance="derived",
            ),
        )
        assert pub2.status_code == 202, pub2.text
        await finish(db, pub2.json()["receipt"])

        fed_after = await client.post(
            "/api/v1/search",
            headers=OWNER,
            json={"query": "topological gap kitaev chain 42"},
        )
        assert fed_after.status_code == 200
        assert fed_after.json()["items"] == []

        mcp_after = await tools.call(
            "search", "test", {"query": "topological gap kitaev chain 42"}, "test", noop
        )
        assert mcp_after["passages"] == []


async def test_f1_owner_dependency_credential_matrix_and_probe_isolation(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 (Addendum A3): approval and producer routes use Owner before DB, match GET /channels,
    and never probe or open a database for non-owner callers."""
    from test_api_exposure import BOGUS, unreachable

    from glm.store import publish_control

    headers_pub = await credential(db, name="curator")
    async with client_for(db) as client:
        put_doc = await client.put(
            f"{BASE}/documents/d1",
            headers=headers_pub,
            json=body(None, "First doc", provenance="derived"),
        )
        assert put_doc.status_code == 202, put_doc.text
    doc_sid = await finish(db, put_doc.json()["receipt"])

    async with db.connection() as conn, transaction(conn):
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Curated candidate", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Candidate v1",
            [ChunkInput(text_content="Candidate v1", char_start=0, char_end=12)],
        )
        await publish_control.hold_source(conn, doc_sid, "owner_modified")
        scope_tokens = {}
        for sc in ("read", "write", "jobs", "tokens", "joplin"):
            tok = await tokens.create(conn, TokenCreate(name=f"tok-{sc}", scopes=[sc]))
            scope_tokens[sc] = tok.token

    unreachable(db)
    db.registry.settings.connect_timeout = 2

    routes_under_test: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", f"/api/v1/notebooks/{{nb}}/sources/{note.id}/approve", {"version": 1}),
        ("DELETE", f"/api/v1/notebooks/{{nb}}/sources/{note.id}/approve", None),
        ("PATCH", "/api/v1/notebooks/{nb}/producers/curator", {"can_attest": True}),
        (
            "POST",
            "/api/v1/notebooks/{nb}/producers/curator/documents/d1/release",
            {"expected_version": 1, "mode": "resume"},
        ),
    ]
    ref_route = ("GET", "/api/v1/notebooks/{nb}/channels", None)
    all_five = [*routes_under_test, ref_route]

    async with client_for(db) as client:
        # Mint shared agent credentials (standard and publisher) via owner API.
        ag_std = await client.post(
            "/api/v1/agent-tokens",
            headers=OWNER,
            json={
                "name": "shared-std",
                "kind": "standard",
                "grants": [{"notebook": "test", "scopes": ["read", "write"]}],
            },
        )
        assert ag_std.status_code == 201, ag_std.text
        shared_std_tok = ag_std.json()["token"]

        ag_pub = await client.post(
            "/api/v1/agent-tokens",
            headers=OWNER,
            json={
                "name": "shared-pub",
                "kind": "publisher",
                "grants": [{"notebook": "test", "scopes": ["ingest"], "producer": "curator"}],
            },
        )
        assert ag_pub.status_code == 201, ag_pub.text
        shared_pub_tok = ag_pub.json()["token"]

        # Obtain owner browser session cookie.
        r_login_owner = await client.post(
            "/api/v1/session",
            headers={"X-GLM-Request": "1"},
            json={"token": "owner-test-token"},
        )
        assert r_login_owner.status_code == 200, r_login_owner.text
        owner_cookies = dict(r_login_owner.cookies)

        r_login_notebook = await client.post(
            "/api/v1/session",
            headers={"X-GLM-Request": "1"},
            json={"token": scope_tokens["read"], "notebook": "test"},
        )
        assert r_login_notebook.status_code == 200, r_login_notebook.text
        notebook_cookie = "; ".join(f"{k}={v}" for k, v in r_login_notebook.cookies.items())

        non_owner_callers: dict[str, dict[str, str]] = {
            "no_credential": {},
            "invalid_bearer": BOGUS,
            "scope_read": {"Authorization": f"Bearer {scope_tokens['read']}"},
            "scope_write": {"Authorization": f"Bearer {scope_tokens['write']}"},
            "scope_jobs": {"Authorization": f"Bearer {scope_tokens['jobs']}"},
            "scope_tokens": {"Authorization": f"Bearer {scope_tokens['tokens']}"},
            "scope_joplin": {"Authorization": f"Bearer {scope_tokens['joplin']}"},
            "publisher_token": headers_pub,
            "shared_agent_standard": {"Authorization": f"Bearer {shared_std_tok}"},
            "shared_agent_publisher": {"Authorization": f"Bearer {shared_pub_tok}"},
        }

        probe_calls: list[str] = []
        conn_calls: list[str] = []
        # Child tasks inherit this marker; an earlier telemetry task keeps its own context.
        request_under_test: ContextVar[bool] = ContextVar("owner_request_under_test", default=False)
        orig_probe = db.registry.probe
        orig_conn = db.registry.connection

        async def spy_probe(slug: str, *args: Any, **kwargs: Any) -> Any:
            if request_under_test.get():
                probe_calls.append(slug)
            return await orig_probe(slug, *args, **kwargs)

        def spy_conn(slug: str) -> Any:
            if request_under_test.get():
                conn_calls.append(slug)
            return orig_conn(slug)

        async def rejected_request(method: str, path: str, **kwargs: Any) -> Any:
            marker = request_under_test.set(True)
            try:
                return await client.request(method, path, **kwargs)
            finally:
                request_under_test.reset(marker)

        monkeypatch.setattr(db.registry, "probe", spy_probe)
        monkeypatch.setattr(db.registry, "connection", spy_conn)

        for caller_name, hdrs in non_owner_callers.items():
            expected_status = 403 if "publisher" in caller_name else 401
            expected_code = "insufficient_scope" if "publisher" in caller_name else "unauthorized"
            for nb in ("test", "offline", "no-such-notebook"):
                outcomes: list[tuple[int, str]] = []
                for method, path_tpl, payload in all_five:
                    probe_calls.clear()
                    conn_calls.clear()
                    resp = await rejected_request(
                        method,
                        path_tpl.format(nb=nb),
                        headers=hdrs,
                        json=payload,
                    )
                    outcomes.append((resp.status_code, resp.json()["code"]))
                    assert probe_calls == [], (caller_name, nb, method, path_tpl, probe_calls)
                    assert conn_calls == [], (caller_name, nb, method, path_tpl, conn_calls)
                assert all(o == (expected_status, expected_code) for o in outcomes), (
                    caller_name,
                    nb,
                    outcomes,
                )

        session_outcomes = []
        for method, path_tpl, payload in all_five:
            probe_calls.clear()
            conn_calls.clear()
            resp = await rejected_request(
                method,
                path_tpl.format(nb="test"),
                headers={"X-GLM-Request": "1", "Cookie": notebook_cookie},
                json=payload,
            )
            session_outcomes.append(
                (
                    method,
                    path_tpl,
                    resp.status_code,
                    resp.json()["code"],
                    probe_calls[:],
                    conn_calls[:],
                )
            )
        assert all(
            status == 403 and code == "insufficient_scope" and not probes and not connections
            for _, _, status, code, probes, connections in session_outcomes
        ), session_outcomes

        # The owner's session succeeds on all five routes.
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in owner_cookies.items())
        for method, path_tpl, payload in all_five:
            resp = await client.request(
                method,
                path_tpl.format(nb="test"),
                headers={"X-GLM-Request": "1", "Cookie": cookie_hdr},
                json=payload,
            )
            assert resp.status_code in {200, 204}, (method, path_tpl, resp.status_code, resp.text)


async def test_owner_isolation_during_previous_telemetry_write(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from test_api_exposure import BOGUS

    from glm.api import auth_delay
    from glm.api.usage import TokenUsageRecorder

    async with db.connection() as conn, transaction(conn):
        issued = await tokens.create(conn, TokenCreate(name="overlap", scopes=["read"]))
    writer_started, release_writer, writer_finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    delay_started, release_delay = asyncio.Event(), asyncio.Event()
    flush = TokenUsageRecorder._flush
    sleep = asyncio.sleep

    async def held_flush(recorder: TokenUsageRecorder) -> None:
        writer_started.set()
        try:
            await release_writer.wait()
            await flush(recorder)
        finally:
            writer_finished.set()

    async def held_delay(seconds: float) -> None:
        if seconds == auth_delay.DELAY_SECONDS:
            delay_started.set()
            await release_delay.wait()
        else:
            await sleep(seconds)

    monkeypatch.setattr(TokenUsageRecorder, "_flush", held_flush)
    monkeypatch.setattr(auth_delay, "asyncio", SimpleNamespace(sleep=held_delay))
    async with client_for(db) as client:
        login = await client.post(
            "/api/v1/session",
            headers={"X-GLM-Request": "1"},
            json={"token": issued.token, "notebook": "test"},
        )
        assert login.status_code == 200
        await asyncio.wait_for(writer_started.wait(), 5)
        probe_calls: list[str] = []
        conn_calls: list[str] = []
        earlier_writer_calls: list[str] = []
        request_under_test: ContextVar[bool] = ContextVar(
            "overlap_request_under_test", default=False
        )
        original_probe, original_connection = db.registry.probe, db.registry.connection

        async def spy_probe(slug: str, *args: Any, **kwargs: Any) -> Any:
            if request_under_test.get():
                probe_calls.append(slug)
            return await original_probe(slug, *args, **kwargs)

        def spy_connection(slug: str) -> Any:
            if request_under_test.get():
                conn_calls.append(slug)
            else:
                earlier_writer_calls.append(slug)
            return original_connection(slug)

        async def reject() -> Any:
            marker = request_under_test.set(True)
            try:
                return await client.get("/api/v1/notebooks/test/channels", headers=BOGUS)
            finally:
                request_under_test.reset(marker)

        monkeypatch.setattr(db.registry, "probe", spy_probe)
        monkeypatch.setattr(db.registry, "connection", spy_connection)
        rejected = asyncio.create_task(reject())
        try:
            await asyncio.wait_for(delay_started.wait(), 5)
            release_writer.set()
            await asyncio.wait_for(writer_finished.wait(), 10)
            assert not rejected.done()
            release_delay.set()
            response = await rejected
            assert response.status_code == 401
            assert earlier_writer_calls == ["test"]
            assert probe_calls == []
            assert conn_calls == []
        finally:
            release_writer.set()
            release_delay.set()
            await asyncio.gather(rejected, return_exceptions=True)


@pytest.mark.parametrize("change", ["advance", "unapprove", "withdraw", "delete", "approve_later"])
async def test_saved_citation_approval_tracks_current_source(db: Sandbox, change: str) -> None:
    from glm.pages.renderer import VERSION

    publisher = await credential(db)
    text = "An approved note at the time of the answer."
    async with client_for(db) as client:
        published = await client.put(
            f"{BASE}/documents/saved-citation",
            headers=publisher,
            json=body(None, text, provenance="derived"),
        )
        assert published.status_code == 202
        source_id = await finish(db, published.json()["receipt"])

        async with db.connection() as conn, transaction(conn):
            if change != "approve_later":
                await sources.set_approval(conn, source_id, 1, "user:owner", "owner")
            chunk = (await chunks.list_version(conn, source_id, 1))[0]
            thread = await chat.create_thread(conn, "Saved citation")
            _, message = await chat.start_exchange(
                conn, thread.id, "Question", ModelRef(profile="fake", provider="fake", model="fake")
            )
            approved_at_answer = change != "approve_later"
            citation = Citation(
                marker=1,
                chunk_id=chunk.id,
                source_id=source_id,
                source_title="Field report",
                source_kind="text",
                provenance="derived",
                approved=approved_at_answer,
                version=1,
                char_start=0,
                char_end=len(text),
                page_from=None,
                page_to=None,
                heading_path=None,
                quote=text,
            )
            answer_text = "Answer [[P1]].\n\nNotice written at answer time."
            message.status = "completed"
            message.content = answer_text
            message.format = "page"
            message.citations = [citation]
            message.page = {
                "renderer_version": VERSION,
                "lang": "en",
                "blocks": [],
                "aliases": {
                    "P1": {
                        "marker": 1,
                        "source_id": source_id,
                        "version": 1,
                        "char_start": 0,
                        "char_end": len(text),
                        "approved": approved_at_answer,
                    },
                    # An alias can survive without a verified citation.
                    "P2": {
                        "marker": 2,
                        "source_id": source_id,
                        "version": 1,
                        "char_start": 0,
                        "char_end": len(text),
                        "approved": approved_at_answer,
                    },
                },
            }
            await chat.finish(conn, message, {})

        if change == "withdraw":
            withdrawn = await client.delete(
                f"{BASE}/documents/saved-citation?expected_version=1", headers=publisher
            )
            assert withdrawn.status_code == 200
        else:
            async with db.connection() as conn, transaction(conn):
                if change == "advance":
                    new_text = "The new approved revision."
                    await sources.add_version(
                        conn,
                        source_id,
                        new_text,
                        [ChunkInput(text_content=new_text, char_start=0, char_end=len(new_text))],
                    )
                    await sources.set_approval(conn, source_id, 2, "user:owner", "owner")
                elif change == "unapprove":
                    await sources.clear_approval(conn, source_id)
                elif change == "delete":
                    await ingestion.delete(conn, source_id, True)
                else:
                    await sources.set_approval(conn, source_id, 1, "user:owner", "owner")

        async with db.connection() as conn:
            snapshot = present(
                await one(
                    conn,
                    "select snapshot from message_citations where message_id=:id",
                    {"id": message.id},
                )
            )["snapshot"]
            loaded = await chat.get_message(conn, message.id)
        assert snapshot == citation.model_dump()

        messages = await client.get(
            f"/api/v1/notebooks/test/threads/{thread.id}/messages", headers=OWNER
        )
        assert messages.status_code == 200
        saved = next(m for m in messages.json()["items"] if m["role"] == "assistant")
        page = await client.get(
            f"/api/v1/notebooks/test/messages/{message.id}/page-data", headers=OWNER
        )
        assert page.status_code == 200, page.text
        page_data = page.json()
        expected = change == "approve_later"
        observations = {
            "loaded": (loaded.citations[0].approved, loaded.support, loaded.content),
            "thread": (saved["citations"][0]["approved"], saved["support"], saved["content"]),
            "page": (
                page_data["citations"][0]["approved"],
                page_data["support"],
                page_data["content"],
            ),
        }
        citations_match = all(
            observed == (expected, "curated" if expected else "derived", answer_text)
            for observed in observations.values()
        )
        aliases = page_data["page"]["aliases"]
        assert citations_match and all(
            alias["approved"] == expected for alias in aliases.values()
        ), (
            observations,
            {name: alias["approved"] for name, alias in aliases.items()},
        )


async def test_f2_historical_version_never_approved(db: Sandbox) -> None:
    """F2 (Addendum A2): old version v1 is never approved when v2 is approved."""
    from glm.mcp.tools import ReadPassage, ReadSource
    from glm.store import mcp as mcp_store
    from glm.store import vectors

    embedder = FakeEmbedder()
    v1_text = "Historical draft v1 text that was superseded."
    v2_text = "Curated final v2 text that the owner approved."
    v1_emb = await embedder.embed_documents([v1_text])
    v2_emb = await embedder.embed_documents([v2_text])

    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Versioned Note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            v1_text,
            [ChunkInput(text_content=v1_text, char_start=0, char_end=len(v1_text))],
            embeddings=v1_emb,
            embedding_set_id=active.id,
        )
        await sources.add_version(
            conn,
            note.id,
            v2_text,
            [ChunkInput(text_content=v2_text, char_start=0, char_end=len(v2_text))],
            embeddings=v2_emb,
            embedding_set_id=active.id,
        )
        # Retain a historical v1 chunk row (is_current=0) before maintenance cleanup so
        # chunk store, MCP read_passage, and HTTP chunk routes can resolve both v1 and v2.
        v1_chunk_id = "01K0000000000000000000V1CH"
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,is_current,text_content,char_start,char_end)
            values(:id,:s,1,0,0,:txt,0,:n)""",
            {"id": v1_chunk_id, "s": note.id, "txt": v1_text, "n": len(v1_text)},
        )
        await sources.set_approval(conn, note.id, 2, "user:owner", "owner")

        v2_chunks = await chunks.list_version(conn, note.id, 2)
        assert len(v2_chunks) == 1
        v2_chunk_id = v2_chunks[0].id

        # Store-level projections: mcp.read_text, mcp.passages_in_range, chunks.*, vectors.nearest
        rt_v1 = await mcp_store.read_text(conn, note.id, 1, 0, len(v1_text))
        rt_v2 = await mcp_store.read_text(conn, note.id, 2, 0, len(v2_text))
        assert bool(rt_v1["approved"]) is False
        assert bool(rt_v2["approved"]) is True

        pir_v1 = await mcp_store.passages_in_range(conn, note.id, 1, 0, len(v1_text), 0)
        pir_v2 = await mcp_store.passages_in_range(conn, note.id, 2, 0, len(v2_text), 0)
        assert len(pir_v1) == 1 and bool(pir_v1[0]["approved"]) is False
        assert len(pir_v2) == 1 and bool(pir_v2[0]["approved"]) is True

        c_v1 = await chunks.get(conn, v1_chunk_id)
        c_v2 = await chunks.get(conn, v2_chunk_id)
        assert c_v1 is not None and c_v1.approved is False
        assert c_v2 is not None and c_v2.approved is True
        assert (await chunks.list_version(conn, note.id, 1))[0].approved is False
        assert (await chunks.list_version(conn, note.id, 2))[0].approved is True
        assert (await chunks.neighbours(conn, v1_chunk_id, 0))[0].approved is False
        assert (await chunks.neighbours(conn, v2_chunk_id, 0))[0].approved is True

        page_v1 = await ingestion.chunk_page(conn, note.id, 1, 50, None)
        page_v2 = await ingestion.chunk_page(conn, note.id, 2, 50, None)
        assert bool(page_v1["items"][0]["approved"]) is False
        assert bool(page_v2["items"][0]["approved"]) is True

        vec_hits = await vectors.nearest(conn, v2_emb[0], k=5)
        vec_by_id = {h.chunk.id: h.chunk for h in vec_hits}
        assert v2_chunk_id in vec_by_id
        assert vec_by_id[v2_chunk_id].approved is True

    # MCP read_source and read_passage (both by version+range and by chunk_id)
    tools = Tools(Answers(db.registry), {"test": LOCAL})
    src_v1 = await tools.read_source("test", ReadSource(source_id=note.id, version=1))
    src_v2 = await tools.read_source("test", ReadSource(source_id=note.id, version=2))
    assert src_v1["approved"] is False
    assert src_v2["approved"] is True
    src_v1_txt = mcp_render.read_source(src_v1)
    src_v2_txt = mcp_render.read_source(src_v2)
    assert "[CURATED:" not in src_v1_txt and "[DERIVED: model-written, not evidence]" in src_v1_txt
    assert "[CURATED: approved note, model-written, not independent evidence]" in src_v2_txt

    pas_v1 = await tools.read_passage(
        "test", ReadPassage(source_id=note.id, version=1, start=0, end=len(v1_text))
    )
    pas_v2 = await tools.read_passage(
        "test", ReadPassage(source_id=note.id, version=2, start=0, end=len(v2_text))
    )
    assert pas_v1["approved"] is False
    assert all(p["approved"] is False for p in pas_v1["passages"])
    assert pas_v2["approved"] is True
    assert all(p["approved"] is True for p in pas_v2["passages"])
    pas_v1_txt = mcp_render.read_passage(pas_v1)
    pas_v2_txt = mcp_render.read_passage(pas_v2)
    assert "[CURATED:" not in pas_v1_txt and "[DERIVED: model-written, not evidence]" in pas_v1_txt
    assert "[CURATED: approved note, model-written, not independent evidence]" in pas_v2_txt

    pas_cid_v1 = await tools.read_passage("test", ReadPassage(chunk_id=v1_chunk_id))
    pas_cid_v2 = await tools.read_passage("test", ReadPassage(chunk_id=v2_chunk_id))
    assert all(p["approved"] is False for p in pas_cid_v1["passages"])
    assert all(p["approved"] is True for p in pas_cid_v2["passages"])
    assert "[CURATED:" not in mcp_render.read_passage(pas_cid_v1)
    assert "[CURATED:" in mcp_render.read_passage(pas_cid_v2)


async def test_f3_page_composer_finish_appends_support_notice(db: Sandbox) -> None:
    """F3 (C6): PageComposer.finish preserves the curated/derived notice on page answers
    in English and Traditional Chinese, and the resulting content passes page validation
    and the page renderer."""
    from glm.answer.service import Prepared
    from glm.answer.types import MessageRequest
    from glm.pages.renderer import Renderer
    from glm.pages.service import PageComposer

    def make_hit(
        idx: int,
        sid: str,
        title: str,
        provenance: str,
        approved: bool,
        text: str,
    ) -> Hit:
        return Hit(
            chunk=RetrieveChunk(
                id=f"01K00000000000000000000C0{idx}",
                source_id=sid,
                version=1,
                ordinal=0,
                is_current=True,
                approved=approved,
                text=text,
                char_start=0,
                char_end=len(text),
                token_estimate=10,
            ),
            source=SourceRef(
                id=sid,
                title=title,
                kind="note" if provenance == "derived" else "text",
                provenance=provenance,  # type: ignore[arg-type]
                approved=approved,
            ),
            score=0.9,
            passage_text=text,
        )

    renderer = Renderer()
    answers = Answers(db.registry)

    en_passages = [
        make_hit(
            1,
            "01K00000000000000000000S01",
            "Original Report",
            "original",
            False,
            "Original thermal reflectivity measurement is 0.85.",
        ),
        make_hit(
            2,
            "01K00000000000000000000S02",
            "Curated Note",
            "derived",
            True,
            "Approved synthesis says cool roofs lower peak load by 15 percent.",
        ),
        make_hit(
            3,
            "01K00000000000000000000S03",
            "Draft Note",
            "derived",
            False,
            "Unapproved draft estimates payback in four years.",
        ),
    ]
    zh_passages = [
        make_hit(
            1,
            "01K00000000000000000000S11",
            "原始報告",
            "original",
            False,
            "原始熱反射率量測值為 0.85。",
        ),
        make_hit(
            2,
            "01K00000000000000000000S12",
            "已核可筆記",
            "derived",
            True,
            "已核可綜合筆記指出涼爽屋頂可降低尖峰負載百分之十五。",
        ),
        make_hit(
            3,
            "01K00000000000000000000S13",
            "草稿筆記",
            "derived",
            False,
            "未核可草稿估計回收期為四年。",
        ),
    ]

    cases = [
        (
            "en_curated",
            "Summarize cool roof findings",
            en_passages,
            "# Cool Roofs\n\n## Findings\n\nCool roofs lower peak load by 15 percent [[P2]].\n",
            "curated",
            "\n\nThis answer is supported only by approved notes, "
            "with no original source evidence.",
        ),
        (
            "en_derived",
            "Summarize cool roof findings",
            en_passages,
            "# Cool Roofs\n\n## Findings\n\nPayback is estimated at four years [[P3]].\n",
            "derived",
            "\n\nThis answer has only derived support, with no original source evidence.",
        ),
        (
            "en_original",
            "Summarize cool roof findings",
            en_passages,
            "# Cool Roofs\n\n## Findings\n\n"
            "Thermal reflectivity is 0.85 [[P1]] and lowers load [[P2]].\n",
            "original",
            None,
        ),
        (
            "zh_curated",
            "請整理涼爽屋頂的研究結果",
            zh_passages,
            "# 涼爽屋頂\n\n## 研究結果\n\n涼爽屋頂可降低尖峰負載百分之十五 [[P2]]。\n",
            "curated",
            "\n\n這個回答只有已核可的筆記支持，尚無原始來源佐證。",
        ),
        (
            "zh_derived",
            "請整理涼爽屋頂的研究結果",
            zh_passages,
            "# 涼爽屋頂\n\n## 研究結果\n\n未核可草稿估計回收期為四年 [[P3]]。\n",
            "derived",
            "\n\n這個回答只有衍生內容支持，尚無原始來源佐證。",
        ),
        (
            "zh_original",
            "請整理涼爽屋頂的研究結果",
            zh_passages,
            "# 涼爽屋頂\n\n## 研究結果\n\n"
            "原始熱反射率量測值為 0.85 [[P1]]，並可降低負載 [[P2]]。\n",
            "original",
            None,
        ),
    ]

    for label, question, passages, body_md, exp_support, exp_suffix in cases:
        prepared = Prepared(
            slug="test",
            thread_id="01K00000000000000000000T01",
            request=MessageRequest(content=question, format="page"),
            profile_name="fake",
            profile=None,  # type: ignore[arg-type]
            notebook_settings={},
            history=[],
        )
        composer = PageComposer(prepared, answers, renderer)
        composer.payload(passages)
        msg = Message(
            id="01K00000000000000000000A01",
            thread_id="01K00000000000000000000T01",
            role="assistant",
            content="",
            status="completed",
            created_at=now(),
        )
        raw_stream = (
            body_md
            + '<glm-meta>{"evidence":"grounded","gap":null,"quotes":[],"suggestions":[]}</glm-meta>'
        )
        msg.content = composer.feed(raw_stream) + composer.flush()
        retry = await composer.after(msg, 1)
        assert retry is None, (label, composer.rendered)
        composer.finish(msg)

        assert msg.format == "page", label
        assert msg.support == exp_support, (label, msg.support)
        if exp_suffix is not None:
            assert msg.content.endswith(exp_suffix), (label, msg.content)
            # Also verify no triple newline before the notice paragraph.
            assert "\n\n\n" not in msg.content, (label, msg.content)
        else:
            for forbidden in (
                "supported only by approved notes",
                "only derived support",
                "只有已核可的筆記支持",
                "只有衍生內容支持",
            ):
                assert forbidden not in msg.content, (label, msg.content)

        # Verify the resulting message.content passes both the page renderer and page validation.
        re_rendered = await renderer.render(
            msg.content, composer.render_aliases, lang=composer.lang
        )
        assert re_rendered.get("ok") is True, (label, re_rendered)
        check_msg = Message(
            id="01K00000000000000000000A02",
            thread_id="01K00000000000000000000T01",
            role="assistant",
            content="",
            status="completed",
            created_at=now(),
        )
        validate_page_draft(
            check_msg,
            msg.content,
            composer.aliases,
            passages,
            {"evidence": "grounded"},
            composer.lang == "zh-TW",
            fallback=False,
        )
        assert check_msg.support == exp_support, label


async def test_f4_http_chunk_views_carry_approved(db: Sandbox) -> None:
    """F4: GET /sources/{id}/chunks and GET /chunks/{chunk_id} return approved=True
    for the approved current version and approved=False for an older version."""
    v1_text = "Version 1 older unapproved chunk text."
    v2_text = "Version 2 current approved chunk text."
    v1_chunk_id = "01K000000000000000000F4V1C"

    async with db.connection() as conn, transaction(conn):
        note = await sources.create(
            conn, SourceCreate(kind="note", title="ChunkView Note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            v1_text,
            [ChunkInput(text_content=v1_text, char_start=0, char_end=len(v1_text))],
        )
        await sources.add_version(
            conn,
            note.id,
            v2_text,
            [ChunkInput(text_content=v2_text, char_start=0, char_end=len(v2_text))],
        )
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,is_current,text_content,char_start,char_end)
            values(:id,:s,1,0,0,:txt,0,:n)""",
            {"id": v1_chunk_id, "s": note.id, "txt": v1_text, "n": len(v1_text)},
        )
        await sources.set_approval(conn, note.id, 2, "user:owner", "owner")
        v2_chunks = await chunks.list_version(conn, note.id, 2)
        v2_chunk_id = v2_chunks[0].id

    async with client_for(db) as client:
        r_list_v1 = await client.get(
            f"/api/v1/notebooks/test/sources/{note.id}/chunks?version=1", headers=OWNER
        )
        assert r_list_v1.status_code == 200
        assert r_list_v1.json()["items"][0]["approved"] is False

        r_list_v2 = await client.get(
            f"/api/v1/notebooks/test/sources/{note.id}/chunks?version=2", headers=OWNER
        )
        assert r_list_v2.status_code == 200
        assert r_list_v2.json()["items"][0]["approved"] is True

        r_detail_v1 = await client.get(
            f"/api/v1/notebooks/test/chunks/{v1_chunk_id}", headers=OWNER
        )
        assert r_detail_v1.status_code == 200
        assert r_detail_v1.json()["chunk"]["approved"] is False

        r_detail_v2 = await client.get(
            f"/api/v1/notebooks/test/chunks/{v2_chunk_id}", headers=OWNER
        )
        assert r_detail_v2.status_code == 200
        assert r_detail_v2.json()["chunk"]["approved"] is True


async def test_f5_mcp_tool_descriptions_reflect_curated_default(db: Sandbox) -> None:
    """F5: MCP search and search_notebooks tool descriptions state that approved notes are
    included by default and marked, and other derived material is included only with
    include_derived."""
    from mcp import types as mtypes

    from glm.mcp.server import create_server

    tools = Tools(Answers(db.registry), {"test": LOCAL})
    single_srv = create_server(tools, notebook="test")
    fed_srv = create_server(tools, notebook=None)

    single_res = await single_srv.request_handlers[mtypes.ListToolsRequest](
        mtypes.ListToolsRequest(method="tools/list")
    )
    fed_res = await fed_srv.request_handlers[mtypes.ListToolsRequest](
        mtypes.ListToolsRequest(method="tools/list")
    )
    assert isinstance(single_res.root, mtypes.ListToolsResult)
    assert isinstance(fed_res.root, mtypes.ListToolsResult)

    for res in (single_res.root, fed_res.root):
        for tool in res.tools:
            assert "Derived material is excluded by default." not in (tool.description or ""), (
                tool.name,
                tool.description,
            )

    search_tool = next(t for t in single_res.root.tools if t.name == "search")
    fed_search_tool = next(t for t in fed_res.root.tools if t.name == "search_notebooks")
    for tool in (search_tool, fed_search_tool):
        desc = tool.description or ""
        assert "Approved notes are included by default and are marked" in desc, (tool.name, desc)
        assert "include_derived" in desc, (tool.name, desc)


async def test_f8_no_second_source_update_when_approval_already_clear(db: Sandbox) -> None:
    """F8: When a revision that does not attest is applied and the approval is already clear
    (cleared by the trigger when add_version advanced current_version), publish.applied does
    not update the source again and updated_at does not change a second time."""
    from glm.store import jobs as jobs_store
    from glm.store import publish as publish_store

    headers = await credential(db)
    text_v1 = "Initial attested synthesis v1."
    text_v2 = "Updated unattested synthesis v2."

    async with client_for(db) as client:
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        r1 = (
            await client.put(
                f"{BASE}/documents/f8-doc",
                headers=headers,
                json=body(None, text_v1, provenance="derived", approved=True),
            )
        ).json()
        sid = await finish(db, r1["receipt"])

        # Enqueue r2 (changed text, approved=False) without running finish() yet so we can
        # observe updated_at across add_version and publish.applied.
        r2 = (
            await client.put(
                f"{BASE}/documents/f8-doc",
                headers=headers,
                json=body(1, text_v2, provenance="derived", approved=False),
            )
        ).json()
        assert r2["version"] == 2

    async with db.connection() as conn, transaction(conn):
        job = await jobs_store.claim(conn, "f8-worker", 60, kinds={"source.ingest"})
        assert job is not None
        previous = await sources.get(conn, sid)
        assert previous is not None and previous.approved is True and previous.current_version == 1

        # Step 1: add_version advances current_version to 2 and trigger clears approval;
        # updated_at changes once here.
        ver_res = await sources.add_version(
            conn,
            sid,
            text_v2,
            [ChunkInput(text_content=text_v2, char_start=0, char_end=len(text_v2))],
        )
        assert ver_res.version == 2
        after_add_version = await sources.get(conn, sid)
        assert after_add_version is not None
        assert after_add_version.approved is False
        assert after_add_version.approval is None
        first_updated_at = after_add_version.updated_at

        await asyncio.sleep(0.02)
        await publish_store.applied(conn, job, ver_res, previous=previous)
        after_applied = await sources.get(conn, sid)
        assert after_applied is not None
        assert after_applied.approved is False
        assert after_applied.updated_at == first_updated_at


async def test_f9_c3_5_mcp_tool_lists_have_no_approve_or_withdraw_tool(db: Sandbox) -> None:
    """F9 (C3.5): The MCP tool lists, of one notebook and of the global server, contain no tool
    that approves or withdraws."""
    from mcp import types as mtypes

    from glm.mcp.server import create_server

    tools = Tools(Answers(db.registry), {"test": LOCAL})
    for nb in ("test", None):
        srv = create_server(tools, notebook=nb)
        res = await srv.request_handlers[mtypes.ListToolsRequest](
            mtypes.ListToolsRequest(method="tools/list")
        )
        assert isinstance(res.root, mtypes.ListToolsResult)
        names = {t.name for t in res.root.tools}
        for t in res.root.tools:
            lowered = t.name.lower()
            assert (
                "approve" not in lowered
                and "unapprove" not in lowered
                and "withdraw" not in lowered
            )
        base_tools = {
            "search",
            "read_passage",
            "read_source",
            "ask",
            "list_sources",
            "get_source",
            "add_source",
            "add_note",
            "source_status",
            "notebook_info",
        }
        if nb == "test":
            assert names == base_tools
        else:
            assert names == base_tools | {"search_notebooks", "ask_notebooks", "list_notebooks"}


async def test_f9_c5b_internal_callers_exclude_approved_notes(db: Sandbox, tmp_path: Path) -> None:
    """F9 (C5b): With an approved note that is the best match for a query, the retrieval of
    learn, studio, and evaluate, and the originals pass of the answer service, do not return it."""
    from glm.answer.service import Prepared
    from glm.answer.settings import AnswerSettings
    from glm.answer.types import MessageRequest
    from glm.dto import new_id
    from glm.evaluate.dataset import Dataset, Document, Evidence, Fact, Question
    from glm.evaluate.runners import run_retrieval
    from glm.jobs.context import JobContext
    from glm.learn import artifacts as learn_artifacts
    from glm.learn import stages as learn_stages
    from glm.learn.runtime import Runtime as LearnRuntime
    from glm.learn.settings import Policy as LearnPolicy
    from glm.retrieve import search as retrieve_search
    from glm.store import jobs as jobs_store
    from glm.store import learn as learn_store
    from glm.store import learn_content, vectors
    from glm.store import studio as studio_store
    from glm.studio.service import Generation
    from glm.studio.settings import StudioSettings
    from glm.studio.types import Create as StudioCreate
    from glm.studio.types import Parameters as StudioParameters

    query = "QuantumZeta999 calibration interval protocol"
    curated_text = (
        "QuantumZeta999 calibration interval protocol QuantumZeta999 calibration interval "
        "protocol is every 14 hours according to the curated synthesis note."
    )
    orig_text = "General maintenance schedule for laboratory instruments and sensors."

    embedder = FakeEmbedder()
    cur_emb = await embedder.embed_documents([curated_text])
    orig_emb = await embedder.embed_documents([orig_text])

    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        cur_src = await sources.create(
            conn, SourceCreate(kind="note", title="Best Match Curated Note", provenance="derived")
        )
        await sources.add_version(
            conn,
            cur_src.id,
            curated_text,
            [ChunkInput(text_content=curated_text, char_start=0, char_end=len(curated_text))],
            embeddings=cur_emb,
            embedding_set_id=active.id,
        )
        await sources.set_approval(conn, cur_src.id, 1, "user:owner", "owner")

        orig_src = await sources.create(
            conn, SourceCreate(kind="text", title="Original Manual", provenance="original")
        )
        await sources.add_version(
            conn,
            orig_src.id,
            orig_text,
            [ChunkInput(text_content=orig_text, char_start=0, char_end=len(orig_text))],
            embeddings=orig_emb,
            embedding_set_id=active.id,
        )
        orig_chunks = await chunks.list_version(conn, orig_src.id, 1)
        orig_chunk_id = orig_chunks[0].id

    # Verify the approved note really is the #1 best match when curated notes are included.
    with_curated = await retrieve_search(
        db.registry,
        db.slug,
        SearchRequest(query=query, include_derived=False, include_curated=True, k=5),
    )
    assert with_curated.hits[0].source.id == cur_src.id
    assert with_curated.hits[0].source.approved is True

    # 1. learn (stages.resolve and artifacts.quality, plus learn_content sampling)
    async with db.connection() as conn, transaction(conn):
        assert await learn_content.sources_for_guides(conn, 10) == [
            {
                "id": orig_src.id,
                "title": "Original Manual",
                "current_version": 1,
                "chunks": 1,
            }
        ]
        # Seed a gap + accepted inbox item and a quality question, and claim a learn job.
        q_vec = await embedder.embed_query(query)
        gap_id = new_id()
        await execute(
            conn,
            """insert into knowledge_gaps
            (id,question,description,state,embedding,embedding_set_id,last_asked_at)
            values(:id,:q,'gap','candidates',:emb,:set_id,systimestamp)""",
            {
                "id": gap_id,
                "q": query,
                "emb": vectors.as_vector(q_vec, active.dims),
                "set_id": active.dims and active.id,
            },
        )
        await execute(
            conn,
            """insert into learn_inbox
            (id,gap_id,url,url_hash,title,snippet,origin,reason,relevance,state,source_id)
            values(:id,:gap,'https://example.com/orig',:uh,'Orig','snip','gap','gap',0.9,'accepted',:sid)""",
            {
                "id": new_id(),
                "gap": gap_id,
                "uh": learn_store.url_hash("https://example.com/orig"),
                "sid": orig_src.id,
            },
        )
        await learn_content.save_question(
            conn,
            orig_chunk_id,
            query,
            "schedule",
            source_id=orig_src.id,
            version=1,
            char_start=0,
            char_end=len(orig_text),
            text_content=orig_text,
        )
        learn_job = await jobs_store.enqueue(conn, "learn.run", {})
        claimed_learn = await jobs_store.claim(conn, "learn-worker", 60, kinds={"learn.run"})
        assert claimed_learn is not None and claimed_learn.id == learn_job.id
        run_row = await learn_store.start_run(conn, claimed_learn)
        assert run_row is not None

    learn_rt = LearnRuntime(
        JobContext(db.registry, db.slug, claimed_learn),
        LearnPolicy(quality_questions=1, quality_k=1),
        owner=run_row["id"],
    )
    res_resolve = await learn_stages.resolve(learn_rt)
    # Neither cur_src nor orig_src matched `query` via text_rank on originals.
    assert res_resolve["resolved"] == []
    res_quality = await learn_artifacts.quality(learn_rt, run_row["id"], active.id)
    # With quality_k=1, learn excludes curated notes so orig_src is rank 1 (recall=1.0, mrr=1.0).
    assert res_quality["quality"]["recall"] == 1.0
    assert res_quality["quality"]["mrr"] == 1.0

    # 2. studio (studio.evidence and Generation.section_context)
    async with db.connection() as conn, transaction(conn):
        studio_ev = await studio_store.evidence(conn, StudioParameters())
        assert {item["source_id"] for item in studio_ev} == {orig_src.id}
        art = await studio_store.create(
            conn,
            StudioCreate(kind="briefing", language="en", parameters=StudioParameters()),
            "user:owner",
        )
        claimed_studio = await jobs_store.claim(
            conn, "studio-worker", 60, kinds={"studio.generate"}
        )
        assert claimed_studio is not None
    gen = Generation(
        JobContext(db.registry, db.slug, claimed_studio),
        art,
        {},
        settings=StudioSettings(),
    )
    cits = await gen.manifest()
    assert {c["source_id"] for c in cits} == {orig_src.id}
    gen.used_guides = True
    gen.guides = [{"text": "Guide summary", "provenance": "derived", "refs": [1]}]
    sec_ev, basis = await gen.section_context(cits, [], "sec-1", query)
    assert basis["source_basis"] in {"guides", "guides_and_originals"}
    assert all(curated_text not in item.get("text", "") for item in sec_ev)

    # 3. evaluate (run_retrieval)
    eval_dir = tmp_path / "eval_c5b"
    (eval_dir / "corpus").mkdir(parents=True)
    (eval_dir / "questions").mkdir(parents=True)
    (eval_dir / "corpus/en-01.md").write_text(orig_text)
    (eval_dir / "corpus/derived-01.md").write_text(curated_text)
    (eval_dir / "corpus/manifest.json").write_text(
        json.dumps(
            [
                Document(
                    id="eval-orig-1",
                    path="en-01.md",
                    title="Original Manual",
                    language="en",
                    provenance="original",
                    kind="file",
                ).model_dump(),
                Document(
                    id="eval-cur-1",
                    path="derived-01.md",
                    title="Best Match Curated Note",
                    language="en",
                    provenance="derived",
                    kind="note",
                ).model_dump(),
            ]
        )
    )
    (eval_dir / "questions/q-cur-1.json").write_text(
        Question(
            id="q-cur-1",
            question=query,
            language="en",
            category="lookup-en",
            answerable=True,
            evidence=[Evidence(document="eval-orig-1", quote=orig_text)],
            facts=[Fact(accept=["schedule"])],
        ).model_dump_json()
    )
    ds = Dataset(eval_dir)
    fp = ds.fingerprint()
    async with db.connection() as conn, transaction(conn):
        await sources.update(
            conn,
            orig_src.id,
            sources.SourcePatch(
                metadata={"evaluation": {"document": "eval-orig-1", "fingerprint": fp}}
            ),
        )
        await sources.update(
            conn,
            cur_src.id,
            sources.SourcePatch(
                metadata={"evaluation": {"document": "eval-cur-1", "fingerprint": fp}}
            ),
        )
    eval_res = await run_retrieval(db.registry, db.slug, ds, variants=["hybrid"])
    assert len(eval_res["results"]) == 1
    eval_row = eval_res["results"][0]
    assert eval_row["metrics"]["derived_hits"] == 0
    assert all(h["source_id"] != cur_src.id for h in eval_row["top_hits"])

    # 4. answer service originals pass (Answers.context)
    answers = Answers(db.registry, settings=AnswerSettings(answer_search_k=1))
    prepared = Prepared(
        slug=db.slug,
        thread_id="",
        request=MessageRequest(content=query, context_mode="retrieval"),
        profile_name="fake",
        profile=None,  # type: ignore[arg-type]
        notebook_settings={},
    )
    mode, passages, trace = await answers.context(prepared, query)
    assert mode == "retrieval"
    # With answer_search_k=1, the first pass returned only cur_src; the originals pass (also k=1)
    # excluded the approved note cur_src and returned orig_src instead.
    assert [h["source_id"] for h in trace["hits"]] == [cur_src.id]
    assert passages[0].source.id == orig_src.id


async def test_f9_c5d_language_cache_separates_include_curated(db: Sandbox) -> None:
    """F9 (C5d): The same question with include_curated=True and then include_curated=False
    does not share a cache entry in SearchPlanner._languages."""
    async with db.connection() as conn, transaction(conn):
        orig_en = await sources.create(
            conn, SourceCreate(kind="text", title="English Only", provenance="original")
        )
        await sources.add_version(
            conn,
            orig_en.id,
            "English original laboratory measurements only.",
            [
                ChunkInput(
                    text_content="English original laboratory measurements only.",
                    char_start=0,
                    char_end=46,
                )
            ],
        )
        await sources.update(conn, orig_en.id, sources.SourcePatch(metadata={"han_ratio": 0.0}))

        cur_zh = await sources.create(
            conn, SourceCreate(kind="note", title="中文核可筆記", provenance="derived")
        )
        zh_text = "這是一篇經過擁有者核可的繁體中文綜合研究筆記。"
        await sources.add_version(
            conn,
            cur_zh.id,
            zh_text,
            [ChunkInput(text_content=zh_text, char_start=0, char_end=len(zh_text))],
        )
        await sources.update(conn, cur_zh.id, sources.SourcePatch(metadata={"han_ratio": 0.9}))
        await sources.set_approval(conn, cur_zh.id, 1, "user:owner", "owner")

    planner = SearchPlanner(db.registry)
    req_curated = SearchRequest(
        query="What are the laboratory measurements?",
        include_derived=False,
        include_curated=True,
    )
    req_orig_only = SearchRequest(
        query="What are the laboratory measurements?",
        include_derived=False,
        include_curated=False,
    )

    assert await planner.needs_translation(db.slug, req_curated) is True
    assert await planner.needs_translation(db.slug, req_orig_only) is False
    assert len(planner._languages) == 2


async def test_f9_c6b_stored_citation_without_approved_counts_as_unapproved(db: Sandbox) -> None:
    """F9 (C6b): A stored citation without the field approved counts as not approved when
    support is computed."""
    async with db.connection() as conn, transaction(conn):
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Legacy Derived Note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Legacy derived note text.",
            [ChunkInput(text_content="Legacy derived note text.", char_start=0, char_end=25)],
        )
        note_chunks = await chunks.list_version(conn, note.id, 1)
        cid = note_chunks[0].id

        thread = await chat.create_thread(conn, "Pre-016 thread")
        _, asst = await chat.start_exchange(
            conn,
            thread.id,
            "Legacy question?",
            ModelRef(profile="fake", provider="fake", model="deterministic"),
        )
        completed = Message(
            id=asst.id,
            thread_id=thread.id,
            role="assistant",
            content="Legacy answer [1].",
            status="completed",
            evidence="none",
            created_at=asst.created_at,
        )
        await chat.finish(conn, completed, {})
        # Insert a pre-016 citation snapshot JSON without the "approved" key.
        await execute(
            conn,
            """insert into message_citations(message_id,marker,source_id,chunk_id,snapshot)
            values(:mid,1,:sid,:cid,:snap)""",
            {
                "mid": asst.id,
                "sid": note.id,
                "cid": cid,
                "snap": json.dumps(
                    {
                        "marker": 1,
                        "chunk_id": cid,
                        "source_id": note.id,
                        "source_title": "Legacy Derived Note",
                        "source_kind": "note",
                        "provenance": "derived",
                        "version": 1,
                        "char_start": 0,
                        "char_end": 25,
                        "page_from": None,
                        "page_to": None,
                        "heading_path": None,
                        "quote": "Legacy derived note text.",
                    }
                ),
            },
        )
        loaded = await chat.get_message(conn, asst.id)
        assert loaded.citations[0].approved is False
        assert loaded.support == "derived"

    async with client_for(db) as client:
        resp = await client.get(
            f"/api/v1/notebooks/test/threads/{thread.id}/messages", headers=OWNER
        )
        assert resp.status_code == 200
        item = resp.json()["items"][1]
        assert item["citations"][0]["approved"] is False
        assert item["support"] == "derived"


def _strip_curation_fields_from_archive(src_path: Path, dst_path: Path) -> None:
    """Rebuild an exported archive with the 016 curation columns and migration removed."""
    from glm.archive.codec import STREAMED
    from glm.archive.container import ArchiveReader, ArchiveWriter

    drop_cols: dict[str, set[str]] = {
        "SOURCES": {"APPROVED_VERSION", "APPROVED_AT", "APPROVED_BY", "APPROVED_VIA"},
        "PUBLISH_PRODUCERS": {"CAN_ATTEST"},
    }
    with src_path.open("rb") as f:
        reader = ArchiveReader(f)
        header = json.loads(json.dumps(reader.header))
        header["migrations"] = [m for m in header["migrations"] if m["version"] != 16]
        header["schema_version"] = max((m["version"] for m in header["migrations"]), default=0)
        keep_by_table: dict[str, list[int]] = {}
        for t in header["tables"]:
            dropped = drop_cols.get(t["name"], set())
            keep_idx = [i for i, c in enumerate(t["columns"]) if c["name"] not in dropped]
            keep_by_table[t["name"]] = keep_idx
            t["columns"] = [t["columns"][i] for i in keep_idx]

        writer = ArchiveWriter()
        writer.header(header)
        for info in reader.tables():
            keep_idx = keep_by_table[info.name]
            writer.begin_table(info.name, [info.kinds[i] for i in keep_idx])
            for values in reader.rows():
                lobs_by_col: dict[int, list[bytes]] = {}
                for col_i, val in enumerate(values):
                    if val is STREAMED:
                        lobs_by_col[col_i] = list(reader.lob())
                writer.row([values[i] for i in keep_idx])
                for i in keep_idx:
                    if values[i] is STREAMED:
                        for chunk in lobs_by_col[i]:
                            writer.lob_chunk(chunk)
                        writer.lob_end()
            writer.end_table()
        assert reader.trailer is not None
        writer.finish(
            {
                "finished_at": reader.trailer.get("finished_at"),
                "rows": reader.trailer.get("rows", 0),
            }
        )
        dst_path.write_bytes(writer.take())


async def test_f10_restore_archive_without_curation_columns(
    db: Sandbox,
    target: Sandbox,  # noqa: F811
    tmp_path: Path,
) -> None:
    """F10 (X lead 11): An archive whose rows have no approval columns and no can_attest restores;
    the sources are not approved and the producers cannot attest."""
    from glm.archive.container import ArchiveReader

    async with db.connection() as conn, transaction(conn):
        issued = await tokens.create(
            conn, TokenCreate(name="pub", scopes=["ingest"], producer="curator")
        )
        await execute(
            conn,
            "update publish_producers set can_attest=1 where id=:id",
            {"id": issued.record.producer_id},
        )
        note = await sources.create(
            conn, SourceCreate(kind="note", title="Curated note", provenance="derived")
        )
        await sources.add_version(
            conn,
            note.id,
            "Approved archive text",
            [ChunkInput(text_content="Approved archive text", char_start=0, char_end=21)],
            embeddings=await FakeEmbedder().embed_documents(["Approved archive text"]),
        )
        await sources.set_approval(conn, note.id, 1, "producer:curator", "producer")

    exported_path = tmp_path / "with_016.glma"
    legacy_path = tmp_path / "before_016.glma"
    await export_file(db.registry, db.slug, exported_path, settings=FAST, without_credentials=False)
    _strip_curation_fields_from_archive(exported_path, legacy_path)

    # Confirm the stripped archive has no approval columns on SOURCES and no CAN_ATTEST.
    with legacy_path.open("rb") as f:
        chk = ArchiveReader(f)
        by_name = {t.name: {c["name"] for c in t.columns} for t in chk.table_infos()}
        assert not (
            by_name["SOURCES"] & {"APPROVED_VERSION", "APPROVED_AT", "APPROVED_BY", "APPROVED_VIA"}
        )
        assert "CAN_ATTEST" not in by_name["PUBLISH_PRODUCERS"]

    res = await restore_file(
        db.registry, "target", legacy_path, settings=FAST, with_credentials=True
    )
    assert res["verification"]["ok"]
    assert 16 in res["migrations_applied_after_load"]

    async with target.connection() as conn:
        restored = present(await sources.get(conn, note.id))
        assert restored.approved is False
        assert restored.approval is None
        raw_src = present(
            await one(
                conn,
                """select approved_version, approved_at, approved_by, approved_via
                from sources where id=:id""",
                {"id": note.id},
            )
        )
        assert raw_src == {
            "approved_version": None,
            "approved_at": None,
            "approved_by": None,
            "approved_via": None,
        }
        prod = present(
            await one(
                conn,
                "select can_attest from publish_producers where id=:id",
                {"id": issued.record.producer_id},
            )
        )
        assert prod["can_attest"] == 0


async def test_f11_status_reports_owner_changed(db: Sandbox) -> None:
    """F11 (Addendum Part O): Status bodies report owner_changed=True under Part O's exact
    conditions, omit it otherwise, and pass the publisher gate while refusing unknown keys."""
    from glm.api.publisher_gate import safe_response

    async with db.connection() as conn, transaction(conn):
        pub_tok = await tokens.create(
            conn, TokenCreate(name="pub", scopes=["ingest"], producer="curator")
        )
    pub_hdr = {"Authorization": f"Bearer {pub_tok.token}"}

    async with client_for(db) as client:
        # 1. A ready revision that the owner did not touch: absent.
        decl_v1 = {
            "expected_version": None,
            "provenance": "derived",
            "title": "Curated synthesis",
            "media_type": "text/markdown",
            "text": "Initial producer synthesis text.",
        }
        put1 = await client.put(
            "/api/v1/notebooks/test/publish/documents/note-o1",
            headers=pub_hdr,
            json=decl_v1,
        )
        assert put1.status_code == 202
        r1 = put1.json()["receipt"]
        await finish(db, r1)
        original = evidence_fields(decl_v1["text"])
        recreated = evidence_fields("Recreated producer text.")

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r1}",
        ):
            st1 = await client.get(url, headers=pub_hdr)
            assert st1.status_code == 200
            b1 = st1.json()
            if "/documents/" in url:
                assert b1.pop("approved") is False
            assert b1 == {
                **original,
                "receipt": r1,
                "version": 1,
                "state": "ready",
                "failure": None,
            }

        # Find source_id for owner actions.
        ls = await client.get("/api/v1/notebooks/test/sources", headers=OWNER)
        assert ls.status_code == 200
        source_id = ls.json()["items"][0]["id"]

        # 2. The owner replaces the text: blocked, and present.
        rep = await client.put(
            f"/api/v1/notebooks/test/sources/{source_id}/text",
            headers=OWNER,
            json={"text": "Owner replaced text."},
        )
        assert rep.status_code == 202

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r1}",
        ):
            st2 = await client.get(url, headers=pub_hdr)
            assert st2.status_code == 200
            b2 = st2.json()
            if "/documents/" in url:
                assert b2.pop("approved") is False
            assert b2 == {
                **original,
                "receipt": r1,
                "version": 1,
                "state": "blocked",
                "failure": {"code": "owner_modified"},
                "owner_changed": True,
            }

        # 3. The owner releases the hold with resume: ready, and still present.
        rel = await client.post(
            "/api/v1/notebooks/test/producers/curator/documents/note-o1/release",
            headers=OWNER,
            json={"expected_version": 1, "mode": "resume"},
        )
        assert rel.status_code == 204

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r1}",
        ):
            st3 = await client.get(url, headers=pub_hdr)
            assert st3.status_code == 200
            b3 = st3.json()
            if "/documents/" in url:
                assert b3.pop("approved") is False
            assert b3 == {
                **original,
                "receipt": r1,
                "version": 1,
                "state": "ready",
                "failure": None,
                "owner_changed": True,
            }

        # 4. The producer then sends the same declaration again: accepted as a new revision,
        # not replayed. When that revision is ready: absent.
        put2 = await client.put(
            "/api/v1/notebooks/test/publish/documents/note-o1",
            headers=pub_hdr,
            json={**decl_v1, "expected_version": 1},
        )
        assert put2.status_code == 202
        b_put2 = put2.json()
        assert b_put2["version"] == 2
        r2 = b_put2["receipt"]
        assert r2 != r1
        await finish(db, r2)

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r2}",
        ):
            st4 = await client.get(url, headers=pub_hdr)
            assert st4.status_code == 200
            b4 = st4.json()
            if "/documents/" in url:
                assert b4.pop("approved") is False
            assert b4 == {
                **original,
                "receipt": r2,
                "version": 2,
                "state": "ready",
                "failure": None,
            }

        # 5. The owner deletes the source: present.
        del_resp = await client.delete(f"/api/v1/notebooks/test/sources/{source_id}", headers=OWNER)
        assert del_resp.status_code == 204

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r2}",
        ):
            st5 = await client.get(url, headers=pub_hdr)
            assert st5.status_code == 200
            b5 = st5.json()
            if "/documents/" in url:
                assert b5.pop("approved") is False
            assert b5 == {
                **original,
                "receipt": r2,
                "version": 2,
                "state": "blocked",
                "failure": {"code": "owner_deleted"},
                "owner_changed": True,
            }

        # 6. A receipt of an older revision (r1), asked for by its id while v2 is held: absent.
        st_old = await client.get(f"/api/v1/notebooks/test/publish/receipts/{r1}", headers=pub_hdr)
        assert st_old.status_code == 200
        b_old = st_old.json()
        assert b_old == {
            **original,
            "receipt": r1,
            "version": 1,
            "state": "blocked",
            "failure": {"code": "owner_deleted"},
        }

        # Continuation of 5: After recreate and a new PUT: absent.
        rel_rec = await client.post(
            "/api/v1/notebooks/test/producers/curator/documents/note-o1/release",
            headers=OWNER,
            json={"expected_version": 2, "mode": "recreate"},
        )
        assert rel_rec.status_code == 204

        # Older receipt r1 while v2 is released (replay_allowed=0 on v2): still absent.
        st_old_rel = await client.get(
            f"/api/v1/notebooks/test/publish/receipts/{r1}", headers=pub_hdr
        )
        assert st_old_rel.status_code == 200
        b_old_rel = st_old_rel.json()
        assert b_old_rel == {
            **original,
            "receipt": r1,
            "version": 1,
            "state": "ready",
            "failure": None,
        }

        put3 = await client.put(
            "/api/v1/notebooks/test/publish/documents/note-o1",
            headers=pub_hdr,
            json={**decl_v1, "expected_version": 2, "text": "Recreated producer text."},
        )
        assert put3.status_code == 202
        r3 = put3.json()["receipt"]
        await finish(db, r3)

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r3}",
        ):
            st5b = await client.get(url, headers=pub_hdr)
            assert st5b.status_code == 200
            b5b = st5b.json()
            if "/documents/" in url:
                assert b5b.pop("approved") is False
            assert b5b == {
                **recreated,
                "receipt": r3,
                "version": 3,
                "state": "ready",
                "failure": None,
            }

        # Also check older receipt r2 when v3 is latest: absent.
        st_old2 = await client.get(f"/api/v1/notebooks/test/publish/receipts/{r2}", headers=pub_hdr)
        assert st_old2.status_code == 200
        b_old2 = st_old2.json()
        assert b_old2 == {
            **original,
            "receipt": r2,
            "version": 2,
            "state": "ready",
            "failure": None,
        }

        # 7. A retraction: absent.
        ret = await client.delete(
            "/api/v1/notebooks/test/publish/documents/note-o1?expected_version=3",
            headers=pub_hdr,
        )
        assert ret.status_code == 200
        r4 = ret.json()["receipt"]

        for url in (
            "/api/v1/notebooks/test/publish/documents/note-o1",
            f"/api/v1/notebooks/test/publish/receipts/{r4}",
        ):
            st7 = await client.get(url, headers=pub_hdr)
            assert st7.status_code == 200
            b7 = st7.json()
            if "/documents/" in url:
                assert b7.pop("approved") is False
            assert set(b7) == {"receipt", "version", "state", "failure"}
            assert b7 == {"receipt": r4, "version": 4, "state": "retracted", "failure": None}

    # Gate checks: owner_changed=True passes; False, None, 1, or any unknown key is refused.
    assert (
        safe_response(
            200,
            {
                "receipt": r1,
                "version": 1,
                "state": "ready",
                "failure": None,
                "owner_changed": True,
            },
        ).status_code
        == 200
    )
    for bad_extra in (
        {"owner_changed": False},
        {"owner_changed": None},
        {"owner_changed": 1},
        {"other_key": True},
        {"owner_changed": True, "other_key": True},
    ):
        assert (
            safe_response(
                200,
                {
                    "receipt": r1,
                    "version": 1,
                    "state": "ready",
                    "failure": None,
                    **bad_extra,
                },
            ).status_code
            == 503
        )


async def test_f12_withdrawal_survives_replay_and_reprocess_and_docs_match(
    db: Sandbox,
) -> None:
    """F12 (H section 5, X lead 6, Addendum A1 & A4): Owner withdrawal of a producer's
    attestation is not restored by declaration replay or source reprocess, only by a new applied
    attesting revision; and documentation files reflect A1, A4, and all seven H section 5 items."""
    from glm.jobs.context import JobContext
    from glm.jobs.handlers.ingest import ingest
    from glm.store import jobs as jobs_store

    headers = await credential(db)
    async with client_for(db) as client:
        await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"can_attest": True},
        )
        decl1 = body(None, text="Attested producer note v1.", provenance="derived", approved=True)
        r1 = await client.put(f"{BASE}/documents/a4-doc", headers=headers, json=decl1)
        assert r1.status_code == 202
        source_id = await finish(db, r1.json()["receipt"])

        src1 = (
            await client.get(f"/api/v1/notebooks/test/sources/{source_id}", headers=OWNER)
        ).json()
        assert src1["approved"] is True
        assert src1["approval"]["via"] == "producer"

        # Owner withdraws the producer's attestation.
        unapp = await client.delete(
            f"/api/v1/notebooks/test/sources/{source_id}/approve", headers=OWNER
        )
        assert unapp.status_code == 200
        assert unapp.json()["approved"] is False

        # Replay of the same declaration (expected_version=1) returns the original receipt and
        # does not bring the approval back.
        replay = await client.put(
            f"{BASE}/documents/a4-doc",
            headers=headers,
            json={**decl1, "expected_version": 1},
        )
        assert replay.status_code == 202
        assert replay.json()["receipt"] == r1.json()["receipt"]
        src_after_replay = (
            await client.get(f"/api/v1/notebooks/test/sources/{source_id}", headers=OWNER)
        ).json()
        assert src_after_replay["approved"] is False
        assert src_after_replay["approval"] is None

        # Reprocessing the source does not bring the approval back either.
        reproc = await client.post(
            f"/api/v1/notebooks/test/sources/{source_id}/reprocess", headers=OWNER
        )
        assert reproc.status_code == 202
        reproc_job_id = reproc.json()["job"]["id"]
        async with db.connection() as conn, transaction(conn):
            claimed = await jobs_store.claim(conn, "reproc-worker", 60, kinds={"source.ingest"})
            assert claimed is not None and claimed.id == reproc_job_id
        await ingest(JobContext(db.registry, db.slug, claimed), claimed.payload)
        async with db.connection() as conn, transaction(conn):
            await jobs_store.complete(conn, claimed, {"ok": True})

        src_after_reproc = (
            await client.get(f"/api/v1/notebooks/test/sources/{source_id}", headers=OWNER)
        ).json()
        assert src_after_reproc["approved"] is False
        assert src_after_reproc["approval"] is None

        # A new applied revision that attests restores approval at the new version.
        decl2 = body(1, text="Attested producer note v2.", provenance="derived", approved=True)
        r2 = await client.put(f"{BASE}/documents/a4-doc", headers=headers, json=decl2)
        assert r2.status_code == 202
        await finish(db, r2.json()["receipt"])
        src_after_v2 = (
            await client.get(f"/api/v1/notebooks/test/sources/{source_id}", headers=OWNER)
        ).json()
        assert src_after_v2["approved"] is True
        assert src_after_v2["approval"]["version"] == 2
        assert src_after_v2["approval"]["via"] == "producer"

    _assert_f12_docs()


def _assert_f12_docs() -> None:
    docs_root = Path(__file__).resolve().parents[2] / "docs"
    assert "docs/api/publish.md" in (docs_root / "API.md").read_text()
    for name in ("ARCHITECTURE.md", "ARCHITECTURE.zh-TW.md"):
        architecture = (docs_root / name).read_text()
        assert "010`–`017" in architecture
        assert "016_curation.sql" in architecture and "017_ingest_reprocess.sql" in architecture
    assert "include_curated=true" in (docs_root / "ARCHITECTURE.zh-TW.md").read_text()
    assert "glm_support" in (docs_root / "api/openai-compat.md").read_text()
    assert "(curated)" in (docs_root / "api/openai-compat.md").read_text()
    assert "include_curated=true" in (docs_root / "api/mcp.md").read_text()
    assert "withdraws it" in (docs_root / "api/ingestion.md").read_text()
    assert "next applied revision that attests" in (docs_root / "api/publish.md").read_text()


def test_c16_architecture_docs_document_single_notebook_derived_search_default() -> None:
    """C16: Single-notebook search keeps include_derived=true by default, returns labelled
    derived hits, names include_derived=false, and documents that the verdict never counts
    derived content."""
    from glm.retrieve.types import SearchRequest

    assert SearchRequest(query="solar").include_derived is True
    docs_root = Path(__file__).resolve().parents[2] / "docs"
    arch_en = (docs_root / "ARCHITECTURE.md").read_text(encoding="utf-8")
    arch_zh = (docs_root / "ARCHITECTURE.zh-TW.md").read_text(encoding="utf-8")

    assert "/notebooks/{slug}/search" in arch_en
    assert "single-notebook search" in arch_en.lower()
    assert "include_derived=true" in arch_en
    assert "include_derived=false" in arch_en
    assert "labelled" in arch_en.lower() and "returned" in arch_en.lower()
    assert "never counted as independent evidence" in arch_en and "verdict" in arch_en.lower()

    assert "/notebooks/{slug}/search" in arch_zh
    assert "單一筆記本搜尋" in arch_zh
    assert "include_derived=true" in arch_zh
    assert "include_derived=false" in arch_zh
    assert "標記" in arch_zh and "回傳" in arch_zh
    assert "絕不計為獨立證據" in arch_zh and "證據判斷" in arch_zh


def test_c16b_include_derived_false_returns_original_passages_only() -> None:
    """C16b: include_derived=false returns original passages only.

    Curated notes stay in only with include_curated=true.
    """
    docs_root = Path(__file__).resolve().parents[2] / "docs"
    arch_en = (docs_root / "ARCHITECTURE.md").read_text(encoding="utf-8")
    arch_zh = (docs_root / "ARCHITECTURE.zh-TW.md").read_text(encoding="utf-8")
    assert "return original passages only" in arch_en
    assert "curated notes stay in only with `include_curated=true`" in arch_en
    assert "originals or curated notes" not in arch_en
    assert "只回傳原始段落" in arch_zh
    assert "已核可筆記僅在 `include_curated=true` 時才納入" in arch_zh
    assert "只納入原始來源或已核可筆記" not in arch_zh
