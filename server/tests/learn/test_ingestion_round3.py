"""Learning/ingestion boundaries after current-passage pruning and URL retention."""

import re
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from ingest_support import http_peer
from learn_support import Sandbox, run, work
from pydantic import SecretStr

from glm.api.app import create_app
from glm.db.sql import execute, one, rows, transaction
from glm.jobs import scheduler
from glm.learn.settings import Policy, WatchInput
from glm.store import ingestion, learn, learn_content, sources


@pytest.mark.parametrize(
    ("language", "watch_title"), [("en", ""), ("zh-Hant", "我的研究 · chosen title")]
)
async def test_scheduled_refresh_and_retention_keep_older_digest_citations(
    db: Sandbox, language: Literal["en", "zh-Hant"], watch_title: str
) -> None:
    edition = 1

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        html = (
            f"<html><head><title>Research edition {edition}</title></head><body><article>"
            f"<p>臺北步行研究 😀𠮷。Original evidence, edition {edition}.</p>"
            "<p>Continuous shade connects people to transit stops.</p>"
            "</article></body></html>"
        )
        return 200, {"Content-Type": "text/html; charset=utf-8"}, html.encode()

    policy = Policy(
        language=language,
        guides=False,
        gaps=False,
        overview=False,
        quality=False,
        notifications=False,
    )
    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            await learn.configure(conn, policy)
            watch = await learn.add_watch(
                conn, WatchInput(kind="url", target=base + "/article", title=watch_title)
            )
        await run(db)
        async with db.connection() as conn, transaction(conn):
            item = (await learn.listing(conn, "inbox"))["items"][0]
            await learn.accept(conn, item["id"])
        await work(db)
        async with db.connection() as conn:
            item = await learn.get(conn, "inbox", item["id"])
            source_id = item["source_id"]
            source = await sources.get(conn, source_id)
            assert source and source.current_version == 1
            assert source.title == (watch_title or "Research edition 1")
            assert source.metadata["title_origin"] == ("given" if watch_title else "document")
            original = await ingestion.version(conn, source_id, 1)
            original_text, original_hash = original["text_content"], original["raw_sha256"]
            assert original_hash
            assert await rows(conn, "select id from chunks where source_id=:s", {"s": source_id})

        initial_run = await run(db, force_digest=True)
        async with db.connection() as conn:
            digest_id = initial_run["digest_source_id"]
            digest = await learn_content.digest_text(conn, digest_id)
            digest_before = digest["text"]
            assert digest["provenance"] == "derived"
        link = next(
            link
            for link in re.findall(r"/n/test/passage\?[^)\s]+", digest_before)
            if parse_qs(urlsplit(link).query).get("source") == [source_id]
        )
        query = parse_qs(urlsplit(link).query)
        assert query["version"] == ["1"]
        start, end = int(query["start"][0]), int(query["end"][0])
        cited_words = original_text[start:end]
        assert "😀𠮷" in cited_words

        edition = 2
        async with db.connection() as conn, transaction(conn):
            # Advance this owned watch occurrence; the production scheduler enqueues it.
            await execute(
                conn,
                "update learn_watches set next_check_at=systimestamp-interval '1' second "
                "where id=:id",
                {"id": watch["id"]},
            )
            await execute(
                conn,
                "update schedules set next_run_at=systimestamp-interval '1' second "
                "where name='learn.daily'",
            )
            assert await scheduler.tick(conn) == 1
            scheduled = await one(
                conn,
                "select payload from jobs where kind='learn.run' "
                "and created_by='system:scheduler' order by id desc fetch first 1 row only",
            )
            assert scheduled and scheduled["payload"]["scheduled"] is True
        await work(db)
        async with db.connection() as conn, transaction(conn):
            source = await sources.get(conn, source_id)
            assert source and source.current_version == 2
            assert source.title == (watch_title or "Research edition 2")
            assert source.metadata["title_origin"] == ("given" if watch_title else "document")
            assert source.metadata["learn"]["candidate_id"] == item["id"]
            assert not await rows(
                conn, "select id from chunks where source_id=:s and version=1", {"s": source_id}
            )
            refreshed = await one(
                conn,
                "select payload from jobs where kind='source.ingest' "
                "and json_value(payload,'$.source_id')=:s "
                "and json_value(payload,'$.reason')='refresh'",
                {"s": source_id},
            )
            assert refreshed and refreshed["payload"]["raw_sha256"] is None
            # Retention starts when the next version was created, not at the old fetch.
            await execute(
                conn,
                "update source_versions set created_at=systimestamp-interval '31' day "
                "where source_id=:s and version=2",
                {"s": source_id},
            )
            await execute(
                conn,
                "update schedules set next_run_at=systimestamp-interval '1' second "
                "where name='ingest.maintain'",
            )
            assert await scheduler.tick(conn) == 1
        await work(db)
        async with db.connection() as conn:
            retained = await ingestion.version(conn, source_id, 1)
            assert retained["raw_sha256"] is None and retained["raw_released_at"] is not None
            assert retained["raw_content_sha256"] == original_hash
            assert retained["text_content"] == original_text
            assert not await one(
                conn, "select 1 n from blobs where sha256=:h", {"h": original_hash}
            )
            assert (await learn_content.digest_text(conn, digest_id))["text"] == digest_before
            assert (await learn_content.evidence(conn, source_id, 1, start, end))[
                "text"
            ] == cited_words
            maintenance = await one(
                conn,
                "select state,progress from jobs where kind='ingest.maintain' "
                "order by id desc fetch first 1 row only",
            )
            assert maintenance and maintenance["state"] == "succeeded"
            assert maintenance["progress"]["versions_released"] == 1

        db.registry.settings.owner_token = SecretStr("followup-owner")
        app = create_app(registry=db.registry)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer followup-owner"},
            ) as client,
        ):
            root = f"/api/v1/notebooks/test/sources/{source_id}"
            response = await client.get(
                root + "/content", params={"version": 1, "start": start, "end": end}
            )
            assert response.status_code == 200
            assert response.json()["text"] == cited_words
            assert response.json()["start"] == start and response.json()["end"] == end
            raw = await client.get(root + "/raw", params={"version": 1})
            assert raw.status_code == 410 and raw.json()["code"] == "source_raw_released"
            assert (await client.get(root + "/raw")).status_code == 200
