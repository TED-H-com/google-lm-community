import json

import pytest
from answer_data import seed
from ingest_support import http_peer
from learn_support import Sandbox, run, work

from glm.db.sql import one, transaction
from glm.learn.settings import Policy, WatchInput
from glm.store import ingestion, jobs, joplin, learn, learn_content


async def test_seeded_guides_quality_and_derived_digest(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebook.example")
    monkeypatch.setattr("glm.learn.digest.discover", lambda: {"channel.notify": object()})
    source = (
        await seed(db.registry, db.slug, [("Unicode", "Evidence uses Unicode 😀𠮷 code points.")])
    )[0][0]
    result = await run(db, Policy(language="en"), force_digest=True)
    assert result["state"] == "completed", result
    assert result["report"]["quality"]["recall"] == 1
    assert result["report"]["quality"]["mrr"] == 1
    async with db.connection() as conn:
        guide = await learn_content.guide(conn, source.id)
        assert guide and guide["provenance"] == "derived"
        citation = guide["body"]["key_points"][0]["citation"]
        original = await ingestion.version(conn, source.id)
        assert (
            original["text_content"][citation["char_start"] : citation["char_end"]]
            == citation["quote"]
        )
        digest = await ingestion.detail(conn, result["digest_source_id"])
        assert digest["provenance"] == "derived" and not digest["enabled"]
        text = (await ingestion.version(conn, digest["id"]))["text_content"]
        assert "Daily digest" in text and "Recall@5: 1.000" in text
        notification = await one(conn, "select payload from jobs where kind='channel.notify'")
        assert notification and notification["payload"] == {
            "target": "all",
            "kind": "digest",
            "title": digest["title"],
            "body_markdown": text + "\n",
            "link": "https://notebook.example/n/test/learn",
            "source_id": digest["id"],
        }
    async with db.connection() as conn, transaction(conn):
        await joplin.set_enabled(conn, True)
        await jobs.enqueue(conn, "joplin.scan", {})
    await work(db)
    async with db.connection() as conn:
        link = await joplin.source_link(conn, digest["id"])
        assert link and link["provenance"] == "derived"
        published = await joplin.get_bytes(conn, link["item_id"] + ".md")
        assert published and "Daily digest" in published.decode()


async def test_watches_inbox_refresh_and_conditional(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = {"text": "Alpha source contains evidence 😀𠮷.", "etag": '"v1"', "cosmetic": ""}
    headers_seen: list[dict[str, str]] = []

    def handler(path: str, body: bytes, headers: dict[str, str]):
        headers_seen.append(headers)
        if path == "/robots.txt":
            return 200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /"
        if path == "/feed":
            return (
                200,
                {"Content-Type": "application/rss+xml"},
                (
                    f"<rss><channel><item><title>Entry</title><link>{base}/entry</link>"
                    "<description>Alpha evidence</description></item></channel></rss>"
                ).encode(),
            )
        if path == "/map":
            return (
                200,
                {"Content-Type": "application/xml"},
                f"<urlset><url><loc>{base}/mapped</loc></url></urlset>".encode(),
            )
        if path == "/page":
            if headers.get("if-none-match") == version["etag"]:
                return 304, {}, b""
            return (
                200,
                {"Content-Type": "text/html", "ETag": version["etag"]},
                f"<html><body><article><p>{version['text']}</p></article><script>{version['cosmetic']}</script></body></html>".encode(),
            )
        return 200, {"Content-Type": "text/plain"}, ("Outside evidence " + path).encode()

    async with http_peer(handler) as base:
        monkeypatch.setenv(
            "GLM_LEARN_FAKE_RESULTS",
            json.dumps([{"url": base + "/search", "title": "Search result"}]),
        )
        policy = Policy(guides=False, overview=False, quality=False, gaps=False, language="en")
        async with db.connection() as conn, transaction(conn):
            page = await learn.add_watch(
                conn,
                WatchInput(
                    kind="url", target=base + "/page", auto_accept=True, relevance_threshold=0
                ),
            )
            await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/feed"))
            await learn.add_watch(conn, WatchInput(kind="query", target="Alpha evidence"))
            await learn.add_watch(
                conn, WatchInput(kind="sitemap", target=base + "/map", url_prefix=base + "/mapped")
            )
        first = await run(db, policy)
        assert first["report"]["candidates"] == 4
        async with db.connection() as conn:
            inbox = (await learn.listing(conn, "inbox"))["items"]
            accepted = next(x for x in inbox if x["url"].endswith("/page"))
            assert accepted["state"] == "accepted"
            sid = accepted["source_id"]
            assert (await ingestion.detail(conn, sid))["current_version"] == 1
        await run(
            db, watch_id=page["id"]
        )  # Seed header validators; ingestion checks unchanged text.
        unchanged = await run(db, watch_id=page["id"])
        assert unchanged["digest_source_id"] is None
        assert any(h.get("if-none-match") == '"v1"' for h in headers_seen)
        version.update(etag='"cosmetic"', cosmetic="var cache=123;")
        await run(db, watch_id=page["id"])
        async with db.connection() as conn:
            assert (await ingestion.detail(conn, sid))["current_version"] == 1
        version.update(etag='"v2"', text="Alpha source now has changed evidence 😀𠮷.")
        changed = await run(db, watch_id=page["id"])
        assert changed["report"]["changes"] == 1
        async with db.connection() as conn:
            assert (await ingestion.detail(conn, sid))["current_version"] == 2
        async with db.connection() as conn, transaction(conn):
            item = next(x for x in inbox if x["url"].endswith("/entry"))
            await learn.reject(conn, item["id"])
            await learn.accept(conn, next(x for x in inbox if x["url"].endswith("/search"))["id"])
        await work(db)
        async with db.connection() as conn:
            assert (await learn.get(conn, "inbox", item["id"]))["state"] == "rejected"


async def test_dry_run_and_budget_digest(db: Sandbox) -> None:
    await seed(db.registry, db.slug, [("Science", "Science needs evidence.")])
    dry = await run(db, Policy(model_calls=0), dry_run=True)
    assert dry["state"] == "dry_run"
    async with db.connection() as conn:
        assert await learn.usage(conn) == {}
    stopped = await run(db, force_digest=False)
    assert stopped["state"] == "budget"
    assert stopped["report"]["budget"] == "model_calls"
    async with db.connection() as conn:
        text = (await ingestion.version(conn, stopped["digest_source_id"]))["text_content"]
        assert "已達每日預算" in text
