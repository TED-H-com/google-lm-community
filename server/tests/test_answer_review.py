"""Review regressions: bilingual planning, verified quotes and ingestion offsets."""

import asyncio
import json
import re
from contextlib import aclosing

import httpx
import pytest
from answer_data import TRANSLATIONS, seed
from conftest import Sandbox
from pydantic import SecretStr
from test_answers import profiles as profiles
from test_answers import thread

from glm.answer.citations import validate
from glm.answer.prompt import SYSTEM, payload
from glm.answer.quotes import locate
from glm.answer.service import Answers
from glm.answer.settings import AnswerSettings
from glm.answer.types import Message, MessageRequest
from glm.api.app import create_app
from glm.db.sql import transaction
from glm.dto import ChunkInput, SourceCreate, SourcePatch, new_id, now
from glm.embed import FakeEmbedder
from glm.ingest import service as ingest
from glm.jobs.worker import Worker
from glm.llm.base import Delta, Final, ModelError, Options, Turn
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.retrieve import fuse, search
from glm.retrieve.planning import SearchPlanner, identifier_only, parse_plan, protected
from glm.retrieve.text import oracle_query, phrases, terms
from glm.retrieve.types import Chunk, Hit, SearchRequest, SourceRef
from glm.store import chat, chunks, retrieval, sources


def test_prompt_and_strict_plans() -> None:
    assert re.findall(r"</?glm[^>]*>", SYSTEM) == ["<glm-meta>", "</glm-meta>"]
    assert list(json.loads(payload("question", []))) == ["passages", "question"]
    for question, translation in TRANSLATIONS.items():
        assert parse_plan(json.dumps(dict(query=question, translation=translation)), question)
    for wrapped in (
        '```json\n{"query":"coffee", "translation":"咖啡"}\n```',
        'Here is the search plan:\n{"query":"coffee", "translation":"咖啡"}\nHope this helps.',
        (
            '```json\n{"query":"燕鷗匯入佇列延遲多久必須暫停？", '
            '"translation":"How long can the Tern (燕鷗) ingest queue lag '
            'before it must be paused?"}\n```'
        ),
        (
            '{"query":"On which day is Tern\'s manual review scheduled?", '
            '"translation":"燕鷗（Tern）的人工審閱排在哪一天？"}'
        ),
        (
            '{"query":"At what battery level does Finch stop background sync?", '
            '"translation":"雀鳥（Finch）在電量多少時停止背景同步？"}'
        ),
        (
            '{"query":"When does Alder\'s quiet period start?", '
            '"translation":"赤楊的夜間靜音從幾點開始？"}'
        ),
    ):
        question = json.loads(wrapped[wrapped.find("{") : wrapped.rfind("}") + 1])["query"]
        assert parse_plan(wrapped, question)
    for word in ("On", "At", "For", "In", "After", "Alder", "Tern", "Cedar"):
        assert not protected(f"{word} which day is review scheduled?")
    for ident in (
        "SIG-9F21",
        "GLM_PUBLIC_URL",
        "RX-410",
        "ORA-51962",
        "v2.0",
        "https://tern.example.test",
        "--scope",
        "UTF",
    ):
        assert ident in protected(f"Check {ident} now.")
        assert identifier_only(ident)
    assert "tern index rebuild" in protected('Run "tern index rebuild" now.')
    for output in (
        '{"query":"coffee", "translation":""}',
        '{"query":"coffee", "translation":"coffee"}',
        '{"query":"coffee", "translation":"咖啡", "extra":1}',
        '{"query":"coffee", "query":"tea", "translation":"咖啡"}',
        '{"query":12, "translation":"咖啡"}',
        '[{"query":"coffee", "translation":"咖啡"}]',
        '{"query":"coffee", "translation":"咖啡"} {"query":"tea", "translation":"茶"}',
    ):
        with pytest.raises(ValueError):
            parse_plan(output, "coffee")
    for token in (
        "Atlas-Z9",
        "ORA-02014",
        "SIG-9F21",
        "GLM_PUBLIC_URL",
        "RX-410",
        "v2.0",
        "iPhone",
        "1Password",
        '"tern index rebuild"',
        '"a quoted string"',
        "「字面文字」",
    ):
        question = f"How does {token} work?"
        with pytest.raises(ValueError, match="literal"):
            parse_plan(json.dumps(dict(query=question, translation="它如何運作？")), question)
        zh_question = f"{token} 如何運作？"
        with pytest.raises(ValueError, match="literal"):
            parse_plan(
                json.dumps(dict(query=zh_question, translation="How does it work?")), zh_question
            )

    with pytest.raises(ValueError, match="literal"):
        parse_plan(
            json.dumps({"query": "產品X1如何運作？", "translation": "How does X2 work?"}),
            "產品X1如何運作？",
        )


async def test_source_language_gate_cache_and_history(db: Sandbox, profiles, monkeypatch) -> None:
    records = await seed(
        db.registry, db.slug, [("中文", "太陽能發電。"), ("English", "Solar power.")]
    )
    zh, en = [record[0].id for record in records]
    pieces = ["太陽能發電。", "海風驅動風機。"]
    vectors = await FakeEmbedder().embed_documents(pieces)
    async with db.connection() as conn, transaction(conn):
        await sources.add_version(
            conn,
            zh,
            "".join(pieces),
            [
                ChunkInput(text_content=pieces[0], char_start=0, char_end=len(pieces[0])),
                ChunkInput(
                    text_content=pieces[1], char_start=len(pieces[0]), char_end=len("".join(pieces))
                ),
            ],
            embeddings=vectors,
        )
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, zh, SourcePatch(metadata={"han_ratio": 1.0}))
        await sources.update(conn, en, SourcePatch(metadata={"han_ratio": 0.0}))

    class CheckedPlanner(FakeModel):
        async def stream(self, system, turns, options):
            assert (await db.registry.pool(db.slug)).busy == 0
            async for event in super().stream(system, turns, options):
                yield event

    fake = CheckedPlanner(translations={"太陽能": "solar power", "solar power": "太陽能"})
    monkeypatch.setattr(profiles, "build", lambda profile: fake)
    planner = SearchPlanner(db.registry, profiles)
    reads = []
    original = retrieval.source_languages

    async def counted(conn, request):
        reads.append(request.source_ids)
        return await original(conn, request)

    monkeypatch.setattr(retrieval, "source_languages", counted)
    zh_request = SearchRequest(query="太陽能", source_ids=[zh])
    for _ in range(2):
        assert (await planner.plan(db.slug, zh_request)).status == "skipped"
    assert len(reads) == 1 and not fake.calls
    assert (
        await planner.plan(db.slug, SearchRequest(query="solar power", source_ids=[en]))
    ).status == "skipped"
    # A filtered aggregate must count sources, not their number of chunks.
    async with db.connection() as conn:
        assert await original(conn, SearchRequest(query="solar")) == {
            "total": 2,
            "chinese": 1,
            "non_chinese": 1,
        }
    assert (await planner.plan(db.slug, SearchRequest(query="太陽能"))).queries == [
        "太陽能",
        "solar power",
    ]
    assert len(fake.calls) == 1
    await planner.plan(db.slug, zh_request, history=[Turn(role="user", content="previous")])
    assert len(fake.calls) == 2
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, zh, SourcePatch(metadata={}))
    assert (await planner.plan(db.slug, zh_request)).status == "skipped"  # cached briefly
    planner.cache_seconds = 0
    assert (await planner.plan(db.slug, zh_request)).status == "expanded"  # unknown
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, zh, SourcePatch(enabled=False))
    assert (await planner.plan(db.slug, zh_request)).status == "skipped"


async def test_planning_failure_deadline_and_same_search_session(
    db: Sandbox, profiles, monkeypatch
) -> None:
    from types import SimpleNamespace

    import glm.retrieve.planning as planning_module

    await seed(db.registry, db.slug, [("Solar", "Solar panels generate electricity.")])
    planner = SearchPlanner(db.registry, profiles, AnswerSettings())
    active_timeout: asyncio.Timeout | None = None

    def capture_timeout(delay: float | None) -> asyncio.Timeout:
        nonlocal active_timeout
        active_timeout = asyncio.timeout(delay)
        return active_timeout

    class SlowModel(FakeModel):
        async def stream(self, system: str, turns: list[Turn], options: Options):
            nonlocal active_timeout
            self.calls.append((system, turns))
            try:
                if active_timeout is not None:
                    active_timeout.reschedule(asyncio.get_running_loop().time())
                    active_timeout = None
                await asyncio.sleep(self.delay)
                if False:  # pragma: no cover
                    yield Delta("")
            except (asyncio.CancelledError, GeneratorExit):
                self.cancelled = True
                raise

    slow = SlowModel(delay=10)
    monkeypatch.setattr(planning_module, "asyncio", SimpleNamespace(timeout=capture_timeout))
    monkeypatch.setattr(profiles, "build", lambda profile: slow)
    plan = await planner.plan(db.slug, SearchRequest(query="太陽能"))
    assert plan.reason == "planning_timeout" and plan.queries == ["太陽能"] and slow.cancelled
    assert (await db.registry.pool(db.slug)).busy == 0
    broken = FakeModel(behavior="error")
    monkeypatch.setattr(profiles, "build", lambda profile: broken)
    assert (
        await planner.plan(db.slug, SearchRequest(query="太陽能"))
    ).reason == "planning_unusable"
    id_plan = await planner.plan(db.slug, SearchRequest(query="ORA-51962"))
    assert id_plan.status == "skipped" and id_plan.reason == "identifier_only"
    dropped_id = FakeModel(translations={"Check ORA-51962": "檢查錯誤"})
    monkeypatch.setattr(profiles, "build", lambda profile: dropped_id)
    assert (
        await planner.plan(db.slug, SearchRequest(query="Check ORA-51962"))
    ).reason == "protected_literal_changed"
    same_lang = FakeModel(translations={"太陽能": "太陽能發電"})
    monkeypatch.setattr(profiles, "build", lambda profile: same_lang)
    assert (
        await planner.plan(db.slug, SearchRequest(query="太陽能"))
    ).reason == "translation_same_language"
    fake = FakeModel(translations={"太陽能": "solar power"})
    monkeypatch.setattr(profiles, "build", lambda profile: fake)
    sessions = []
    original = retrieval.search

    async def observed(conn, *args):
        sessions.append((conn.session_id, conn.serial_num))
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", observed)
    result = await search(
        db.registry, db.slug, SearchRequest(query="太陽能", expand=True), planner=planner
    )
    assert result.queries == ["太陽能", "solar power"]
    assert len(sessions) == 2 and len(set(sessions)) == 1
    for hit in result.hits:
        parts = [
            (rank.score if rank.score > 0 else 1 / (60 + rank.rank)) / (60 + rank.rank)
            for rank in hit.query_ranks
        ]
        assert hit.score == pytest.approx(max(parts) + 0.01 * (sum(parts) - max(parts)))
    sessions.clear()
    await search(db.registry, db.slug, SearchRequest(query="Solar"), queries=["Solar", "Solar"])
    assert len(sessions) == 1


async def test_expansion_http_event_and_trace(db: Sandbox, profiles, monkeypatch) -> None:
    await seed(db.registry, db.slug, [("English", "Solar panels generate electricity.")])
    db.registry.settings.owner_token = SecretStr("owner")
    fake = FakeModel(translations={"太陽能如何發電？": "How do solar panels generate electricity?"})
    monkeypatch.setattr(profiles, "build", lambda profile: fake)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    base = "/api/v1/notebooks/test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer owner"},
    ) as client:
        plain = await client.post(base + "/search", json={"query": "太陽能如何發電？"})
        assert plain.status_code == 200 and plain.json()["planning"] is None and not fake.calls
        expanded = await client.post(
            base + "/search", json={"query": "太陽能如何發電？", "expand": True}
        )
        assert expanded.status_code == 200, expanded.text
        assert len(expanded.json()["queries"]) == 2 and len(fake.calls) == 1
        tid = (await client.post(base + "/threads", json={})).json()["id"]
        response = await client.post(
            base + f"/threads/{tid}/messages", json={"content": "太陽能如何發電？"}
        )
        events = [
            (frame.splitlines()[0][7:], json.loads(frame.split("data: ")[1]))
            for frame in response.text.split("\n\n")
            if frame.startswith("event: ")
        ]
        assert [name for name, _ in events][-2:] == ["message.completed", "thread.updated"]
        found = next(data for name, data in events if name == "retrieval")
        assert found["queries"] == expanded.json()["queries"]
        message = next(data["message"] for name, data in events if name == "message.completed")
    async with db.connection() as conn:
        trace = await chat.get_trace(conn, message["id"])
    assert trace["queries"] == found["queries"]
    assert trace["planning"]["status"] == "expanded"
    assert trace["hits"][0]["query_ranks"]


async def test_cross_language_quote_ranges(db: Sandbox) -> None:
    prefix = "無關開頭😀𠮷。 "
    sentence = "Cold brew coffee steeps in cool water for twelve hours."
    text = prefix + sentence + "\nThe cafe\u0301 serves\t  tea.\nLater unrelated text."
    records = await seed(db.registry, db.slug, [("Coffee", text)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="coffee"))).hits

    def check(quotes, expected):
        message = Message(
            id=new_id(),
            thread_id=new_id(),
            role="assistant",
            status="completed",
            content="冷泡咖啡需要浸泡十二小時。[1]",
            created_at=now(),
        )
        warnings = validate(message, hits, {"evidence": "grounded", "quotes": quotes}, True)
        assert len(message.citations) == 1
        citation = message.citations[0]
        assert citation.quote == expected
        assert text[citation.char_start : citation.char_end] == expected
        return citation, warnings

    citation, warnings = check([{"marker": 1, "quote": sentence}], sentence)
    assert citation.char_start == len(prefix) and not warnings
    _, warnings = check(
        [{"marker": 1, "quote": sentence}, {"marker": 999, "quote": "fabricated"}], sentence
    )
    assert warnings == ["Ignored quote for unused marker [999]"]
    _, warnings = check([{"marker": 1, "quote": "Coffee cures all diseases."}], text)
    assert warnings == ["Ignored unverified quote for marker [1]"]
    expected = "The cafe\u0301 serves\t  tea."
    check([{"marker": 1, "quote": "The café serves tea."}], expected)
    check(
        [{"marker": 1, "quote": sentence}, {"marker": 1, "quote": "The café serves tea."}],
        sentence + "\n" + expected,
    )
    # Neighbor context is never a valid quotation target.
    hits[0].passage_text += " Neighbors alone."
    _, warnings = check([{"marker": 1, "quote": "Neighbors alone."}], text)
    assert warnings
    async with db.connection() as conn:
        assert (
            await chunks.read_range(
                conn, records[0][0].id, 1, citation.char_start, citation.char_end
            )
            == sentence
        )
    assert locate("😀𠮷white  space", "whitespace") == (2, 14)
    assert locate("😀𠮷각", "각") == (2, 3)
    assert locate("😀𠮷a\u0315\u0300", "à\u0315") == (2, 5)


@pytest.mark.parametrize("failure", [False, True])
async def test_completion_precedes_title(db: Sandbox, profiles, monkeypatch, failure) -> None:
    await seed(db.registry, db.slug, [("太陽能", "太陽能板使用日光發電。")])
    entered, release = asyncio.Event(), asyncio.Event()

    class BlockTitle(FakeModel):
        async def stream(self, system, turns, options):
            if system.startswith("Title"):
                assert (await db.registry.pool(db.slug)).busy == 0
                entered.set()
                await release.wait()
                if failure:
                    raise ModelError("test", "title unavailable")
            async for event in super().stream(system, turns, options):
                yield event

    monkeypatch.setattr(profiles, "build", lambda profile: BlockTitle())
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    prepared = await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板如何發電？"))
    async with aclosing(answers.events(prepared)) as events:
        message = None
        async for event in events:
            if event.name == "message.completed":
                message = event.data["message"]
                break
        assert message is not None
        assert not entered.is_set()
        async with db.connection() as conn:
            assert (await chat.get_message(conn, message["id"])).status == "completed"
        pending = asyncio.create_task(anext(events))
        await asyncio.wait_for(entered.wait(), 2)
        assert not pending.done()
        release.set()
        updated = await pending
        assert updated.name == "thread.updated" and updated.data["thread"]["id"] == tid
        assert updated.data["thread"]["title"] == "太陽能板如何發電？"
        assert [e async for e in events] == []


async def test_ingest_answer_content_offsets(db: Sandbox, profiles: Profiles, monkeypatch) -> None:
    sentences = [
        "太陽能板將日光轉換為電力。",
        "Batteries store surplus power for use after sunset.",
    ]
    ids = []
    async with db.connection() as conn, transaction(conn):
        for index, sentence in enumerate(sentences):
            created = await ingest.create(
                conn,
                SourceCreate(kind="note", title=f"Energy {index}", media_type="text/markdown"),
                ("😀𠮷 開頭不是引用。\n\n" + sentence).encode(),
            )
            ids.append(created["source"]["id"])
    worker = Worker(db.registry)
    async with asyncio.timeout(30):
        for _ in range(30):
            if not await worker.tick():
                break
            await worker.drain()
    async with db.connection() as conn:
        for sid in ids:
            source = await sources.get(conn, sid)
            assert source and source.status == "ready"

    class Bilingual(FakeModel):
        async def stream(self, system, turns, options):
            if system != SYSTEM:
                async for event in super().stream(system, turns, options):
                    yield event
                return
            data = json.loads(turns[-1].content)
            claims, quotes = [], []
            for p in data["passages"]:
                for i, sentence in enumerate(sentences):
                    if sentence in p["citation_target"]:
                        claims.append(
                            (
                                "太陽能板利用日光發電。"
                                if i == 0
                                else "電池儲存多餘電力供日落後使用。"
                            )
                            + f"[{p['marker']}]"
                        )
                        quotes.append({"marker": p["marker"], "quote": sentence})
            # Also exercise persisted trace warnings, never trust fabricated quoted words.
            quotes.append({"marker": quotes[0]["marker"], "quote": "fabricated quotation"})
            text = (
                "\n".join(claims)
                + "\n<glm-meta>"
                + json.dumps(
                    {
                        "evidence": "grounded",
                        "gap": None,
                        "quotes": quotes,
                        "suggestions": [],
                    }
                )
                + "</glm-meta>"
            )
            yield Delta(text)
            yield Final(text, "end_turn")

    monkeypatch.setattr(profiles, "build", lambda profile: Bilingual())
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    base = "/api/v1/notebooks/test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer owner"},
    ) as client:
        result = await client.post(
            base + "/ask", json={"question": "太陽能如何發電和儲能？", "context_mode": "full"}
        )
        assert result.status_code == 200, result.text
        message = result.json()["message"]
        assert message["status"] == "completed"
        assert {c["source_id"] for c in message["citations"]} == set(ids)
        for citation in message["citations"]:
            response = await client.get(
                base + f"/sources/{citation['source_id']}/content",
                params={
                    "version": citation["version"],
                    "start": citation["char_start"],
                    "end": citation["char_end"],
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["text"] == citation["quote"]
            assert citation["quote"] in sentences
            assert citation["char_start"] >= len("😀𠮷 開頭不是引用。\n\n")
    async with db.connection() as conn:
        trace = await chat.get_trace(conn, message["id"])
        assert any("unverified quote" in w for w in trace["warnings"])


def test_fuse_top_single_query_beats_mediocre_both_and_deterministic_ties() -> None:
    def make_hit(
        chunk_id: str,
        title: str,
        ordinal: int,
        score: float,
        vector_rank: int | None,
        text_rank: int | None,
    ) -> Hit:
        return Hit(
            chunk=Chunk(
                id=chunk_id,
                source_id="src-" + title,
                version=1,
                ordinal=ordinal,
                is_current=True,
                text="text",
                char_start=ordinal * 10,
                char_end=ordinal * 10 + 4,
            ),
            source=SourceRef(id="src-" + title, title=title, kind="note", provenance="original"),
            score=score,
            vector_rank=vector_rank,
            text_rank=text_rank,
            passage_text="text",
        )

    # Mediocre hit at rank 21 in q1 and rank 28 in q2, vs top hit at rank 1 in q2 alone.
    q1 = [
        make_hit(f"01J000000000000000000000{i:02d}", f"Doc-{i:02d}", 0, 1 / (60 + i), i, None)
        for i in range(1, 21)
    ]
    mediocre_q1 = make_hit("01J99999999999999999999999", "Mediocre", 0, 1 / 81, 21, None)
    q1.append(mediocre_q1)

    top_translated = make_hit("01JZZZZZZZZZZZZZZZZZZZZZZZ", "TargetZh", 0, 1 / 61 + 1 / 61, 1, 1)
    q2 = [top_translated] + [
        make_hit(f"01J100000000000000000000{i:02d}", f"Other-{i:02d}", 0, 1 / (60 + i), i, None)
        for i in range(2, 28)
    ]
    mediocre_q2 = make_hit("01J99999999999999999999999", "Mediocre", 0, 1 / 88, 28, None)
    q2.append(mediocre_q2)

    fused = fuse([q1, q2], ["en query", "zh query"], k=5)
    assert fused[0].chunk.id == top_translated.chunk.id
    assert all(h.chunk.id != mediocre_q1.chunk.id for h in fused)

    # Equal-score ties across queries break deterministically by
    # (source.title, ordinal, char_start), not chunk.id.
    tie_a = make_hit("01JZZZZZZZZZZZZZZZZZZZZZZA", "Alpha", 2, 1 / 61, 1, None)
    tie_b = make_hit("01J0000000000000000000000B", "Beta", 1, 1 / 61, 1, None)
    tie_c = make_hit("01JYYYYYYYYYYYYYYYYYYYYYYC", "Alpha", 1, 1 / 61, 1, None)
    ordered = fuse([[tie_a], [tie_b], [tie_c]], ["q1", "q2", "q3"], k=3)
    assert [(h.source.title, h.chunk.ordinal) for h in ordered] == [
        ("Alpha", 1),
        ("Alpha", 2),
        ("Beta", 1),
    ]


async def test_compound_identifier_phrases_hostile_input_and_identifier_only_hybrid(
    db: Sandbox,
) -> None:
    assert phrases("Check 2026-09-07 and ORA-51962 in v2.0 at /api/v1/ask") == [
        ("2026", "09", "07"),
        ("ORA", "51962"),
        ("v2", "0"),
        ("api", "v1", "ask"),
    ]
    assert phrases("well-known follow-up state-of-the-art") == []
    q = oracle_query("2026-09-07 ORA-51962")
    assert q == "({2026} {09} {07})*8,({ORA} {51962})*8,{2026},{09},{07},{ORA},{51962}"

    # Oversize tokens are dropped, never truncated into shorter literals.
    assert terms("a" * 5000) == []
    assert oracle_query("a" * 5000) is None
    assert terms("head " + ("x" * 15980) + " " + ("y" * 5000)) == ["head"]
    assert phrases(("a" * 5000) + "-1") == []

    hostile = (
        r"{ } % $ ? \ NEAR((a, b), 1) ABOUT(secret) WITHIN title " + ("z" * 5000) + " 2026-09-07"
    )
    hostile_q = oracle_query(hostile)
    assert hostile_q is not None
    assert "z" * 10 not in hostile_q
    for token in re.findall(r"\{([^}]*)\}", hostile_q):
        assert token.isalnum()

    await seed(
        db.registry,
        db.slug,
        [
            ("TelemetryA", "Sample 07-09 recorded 2026 events in buffer 07 during window 09."),
            ("TelemetryB", "Window 09-07 logged 2026 packets across 09 nodes and 07 shards."),
            ("WindowNote", "The maintenance freeze window is scheduled for 2026-09-07."),
        ],
    )
    # An all-stop-word phrase must remain a valid Oracle Text query too.
    for stop_phrase in ("to/from", "and/or", "in/on"):
        await search(db.registry, db.slug, SearchRequest(query=stop_phrase, mode="text"))
    res_hostile = await search(db.registry, db.slug, SearchRequest(query=hostile, mode="hybrid"))
    assert res_hostile.hits[0].source.title == "WindowNote"
    res_id = await search(db.registry, db.slug, SearchRequest(query="2026-09-07", mode="hybrid"))
    assert res_id.hits[0].source.title == "WindowNote"
    assert res_id.hits[0].text_rank == 1


async def test_derived_evidence_level_and_context_budget_never_displaces_original(
    db: Sandbox, profiles: Profiles
) -> None:
    orig_tern = "The Tern ingest queue must be paused when lag exceeds 17 minutes."
    orig_harbor = (
        "Harbor export bundles expire after 73 hours. "
        "During quarterly reviews, the Harbor maintainers compare audit trails "
        "against Beacon operational logs to verify compliance."
    )
    derived_summary = (
        "The summary asserts that Tern insurance is Aerolite Mutual. "
        "The summary asserts that Harbor compliance is ISO-99971."
    )
    await seed(
        db.registry,
        db.slug,
        [("Tern incident playbook", orig_tern), ("Harbor export policy", orig_harbor)],
    )
    async with db.connection() as conn, transaction(conn):
        d_src = await sources.create(
            conn,
            SourceCreate(
                kind="note",
                provenance="derived",
                title="AI summary with unsupported additions",
                metadata={"han_ratio": 0.0},
            ),
        )
        await sources.add_version(
            conn,
            d_src.id,
            derived_summary,
            [ChunkInput(text_content=derived_summary, char_start=0, char_end=len(derived_summary))],
            embeddings=await FakeEmbedder().embed_documents([derived_summary]),
        )

    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    ex = await answers.answer(
        await answers.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="What does the notebook establish about Tern insurance?",
                source_ids=[d_src.id],
            ),
        )
    )
    msg = ex.assistant_message
    assert msg.evidence == "none"
    assert any(c.provenance == "derived" for c in msg.citations)
    assert "This answer has only derived support, with no original source evidence." in msg.content

    # Harbor compliance is partly answered by the original verification procedure.
    # A separate unsupported certification claim must not erase that original evidence.
    hits = (
        await search(
            db.registry,
            db.slug,
            SearchRequest(
                query="What does the notebook establish about Harbor compliance?",
                include_derived=True,
            ),
        )
    ).hits
    hits.sort(key=lambda p: p.source.provenance == "derived")
    harbor_msg = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content=(
            "The original sources describe how Harbor compliance is verified [1], "
            "but they do not name any compliance standard. "
            "A model-written summary says Harbor compliance is ISO-99971 [3]. "
            "No original source confirms this."
        ),
        created_at=now(),
    )
    validate(
        harbor_msg,
        hits,
        {
            "evidence": "partial",
            "gap": (
                "No original source names a compliance standard for Harbor; "
                "only an unsupported model-written summary claims ISO-99971."
            ),
        },
        False,
    )
    assert harbor_msg.evidence == "partial"
    assert (
        "This answer has only derived support, with no original source evidence."
        not in harbor_msg.content
    )

    # When context budget or top-k is tight, derived passages go first and never displace originals.
    from glm.embed import estimate_tokens

    orig_only = [h for h in hits if h.source.provenance == "original"]
    assert len(orig_only) == 2
    two_orig_budget = sum(estimate_tokens(payload("", [h])) for h in orig_only)
    tight_retrieval = Answers(
        db.registry,
        profiles,
        AnswerSettings(
            answer_full_threshold=128,
            answer_search_k=2,
            answer_context_tokens=two_orig_budget,
        ),
    )
    mode, chosen, _ = await tight_retrieval.context(
        await tight_retrieval.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="What does the notebook establish about Tern insurance?",
                context_mode="retrieval",
            ),
        ),
        "What does the notebook establish about Tern insurance?",
    )
    assert mode == "retrieval"
    assert len(chosen) == 2
    assert all(h.source.provenance == "original" for h in chosen)

    tight_full = Answers(
        db.registry,
        profiles,
        AnswerSettings(
            answer_full_threshold=10000,
            answer_full_max_tokens=two_orig_budget,
        ),
    )
    mode_full, chosen_full, _ = await tight_full.context(
        await tight_full.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="What does the notebook establish about Tern insurance?",
                context_mode="full",
            ),
        ),
        "What does the notebook establish about Tern insurance?",
    )
    assert mode_full == "full"
    assert len(chosen_full) == 2
    assert all(h.source.provenance == "original" for h in chosen_full)


async def test_split_table_header_anchor_in_retrieval_and_prompt(
    db: Sandbox, profiles: Profiles
) -> None:
    from glm.embed import estimate_tokens, for_notebook

    header_text = "| Code | Cold SLA | Warm SLA |\n| --- | --- | --- |"
    row_text = "| H-409 | 50 minutes | 14 minutes |"
    full_text = header_text + "\n" + row_text
    anchor_header = {
        "char_start": 0,
        "char_end": len(header_text),
        "text": header_text,
    }
    embedder = await for_notebook(db.registry, db.slug)
    vectors = await embedder.embed_documents([header_text, row_text])
    async with db.registry.connection(db.slug) as conn, transaction(conn):
        src = await sources.create(conn, SourceCreate(kind="note", title="SLA Table"))
        await sources.add_version(
            conn,
            src.id,
            full_text,
            [
                ChunkInput(
                    text_content=header_text,
                    char_start=0,
                    char_end=len(header_text),
                    token_estimate=estimate_tokens(header_text),
                    heading_path="SLA Table",
                    anchor=None,
                ),
                ChunkInput(
                    text_content=row_text,
                    char_start=len(header_text) + 1,
                    char_end=len(full_text),
                    token_estimate=estimate_tokens(row_text),
                    heading_path="SLA Table",
                    anchor={"table_header": anchor_header},
                ),
            ],
            embeddings=vectors,
        )

    res = await search(db.registry, db.slug, SearchRequest(query="H-409", k=5))
    by_text = {h.chunk.text: h for h in res.hits}
    assert by_text[row_text].chunk.table_header == anchor_header
    assert by_text[header_text].chunk.table_header is None

    prompt_data = json.loads(
        payload("What is the Cold SLA for H-409?", [by_text[row_text], by_text[header_text]])
    )
    assert prompt_data["passages"][0]["table_header"] == header_text
    assert prompt_data["passages"][0]["citation_target"] == row_text
    assert "table_header" not in prompt_data["passages"][1]
    assert "table_header" in SYSTEM

    # Quote verification checks citation_target only; quoting from table_header is unverified.
    tid = await thread(db)
    service = Answers(db.registry, profiles, AnswerSettings(answer_search_k=1))
    ex = await service.answer(
        await service.prepare(
            db.slug,
            tid,
            MessageRequest(content="What is the Cold SLA for H-409?", context_mode="retrieval"),
        )
    )
    msg = ex.assistant_message
    assert msg.evidence == "grounded"
    assert msg.citations and msg.citations[0].quote == row_text
    assert not msg.warnings

    bad_quote_msg = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="For H-409 the Cold SLA is 50 minutes [1].",
        created_at=now(),
    )
    quote_warnings = validate(
        bad_quote_msg,
        [by_text[row_text]],
        {
            "evidence": "grounded",
            "gap": None,
            "quotes": [{"marker": 1, "quote": "| Code | Cold SLA | Warm SLA |"}],
        },
        False,
    )
    assert quote_warnings == ["Ignored unverified quote for marker [1]"]


@pytest.mark.parametrize(
    "literal", ["73019", "/srv/research/config.toml", "../notes/data.md", "user@example.test"]
)
def test_plans_preserve_complete_numeric_path_and_address_literals(literal: str) -> None:
    assert literal in protected(f"Inspect {literal} now")
    assert identifier_only(literal)
    for question, translation in (
        (f"Inspect {literal} now", "請檢查替代值"),
        (f"請檢查 {literal}", "Inspect the replacement now"),
    ):
        with pytest.raises(ValueError, match="literal"):
            parse_plan(json.dumps({"query": question, "translation": translation}), question)


@pytest.mark.parametrize(
    "literal,changed", [("RX-410", "RX-4100"), ("RX-410", "RX-410-extra"), ("v2.0", "v2.01")]
)
def test_planner_rejects_identifier_prefix_matches(literal: str, changed: str) -> None:
    question = f"How does {literal} work?"
    with pytest.raises(ValueError, match="literal"):
        parse_plan(
            json.dumps({"query": question, "translation": f"{changed} 如何運作？"}), question
        )


@pytest.mark.parametrize("title", [None, "Repeated title"])
async def test_equal_rank_documents_use_content_not_random_ids(db: Sandbox, title) -> None:
    import hashlib

    texts = ["Marker apple 🌿𠮷.", "Marker berry 🌿𠮷."]
    expected = sorted(texts, key=lambda t: hashlib.sha256(t.encode()).hexdigest())
    # Insert in the opposite order so time-based/random IDs cannot define this order.
    await seed(db.registry, db.slug, [(title, text) for text in reversed(expected)])
    result = await search(db.registry, db.slug, SearchRequest(query="Marker", mode="text"))
    assert [h.chunk.text for h in result.hits] == expected
    left, right = result.hits
    left.score = right.score = 1 / 61
    fused = fuse([[right], [left]], ["query one", "query two"], 2)
    assert [h.chunk.text for h in fused] == expected


async def test_planner_uses_answer_history_window(
    db: Sandbox, profiles: Profiles, monkeypatch
) -> None:
    from glm.answer.types import ModelRef
    from glm.embed import estimate_tokens
    from glm.retrieve.planning import PLAN_SYSTEM

    seeded = await seed(db.registry, db.slug, [("English", "Solar panels generate electricity.")])
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, seeded[0][0].id, SourcePatch(metadata={"han_ratio": 0.0}))
    settings = AnswerSettings(answer_history_tokens=128)
    fake = FakeModel(translations={"太陽能": "solar power"})
    monkeypatch.setattr(profiles, "build", lambda profile: fake)
    answers = Answers(db.registry, profiles, settings=settings)
    model_ref = ModelRef(profile="fake", provider="fake", model="fake")

    async def seed_turns(pairs: list[tuple[str, str]]) -> str:
        tid = await thread(db)
        async with db.connection() as conn, transaction(conn):
            for user_text, assistant_text in pairs:
                _, assistant = await chat.start_exchange(conn, tid, user_text, model_ref)
                assistant.status = "completed"
                assistant.content = assistant_text
                await chat.finish(conn, assistant, {})
        return tid

    # Case 1: trailing window trims older turns and drops a leading assistant turn;
    # planner receives the exact same turns list as the answer prompt.
    mid_q = "context " * 160  # > 128 tokens so window stops before this user turn
    assert estimate_tokens(mid_q) > settings.answer_history_tokens
    tid1 = await seed_turns(
        [
            ("q1 " + "old " * 20, "a1 " + "old " * 20),
            (mid_q, "mid reply kept briefly then popped"),
            ("recent q", "recent a"),
        ]
    )
    prepared1 = await answers.prepare_exchange(
        db.slug, tid1, MessageRequest(content="太陽能"), auto_title=False
    )
    await answers.answer(prepared1)
    plan_call = next(turns for system, turns in fake.calls if system == PLAN_SYSTEM)
    answer_call = next(turns for system, turns in fake.calls if system == SYSTEM)
    plan_history = json.loads(plan_call[0].content)["conversation"]
    assert plan_history == [t.model_dump() for t in answer_call[:-1]]
    assert plan_history == [
        {"role": "user", "content": "recent q"},
        {"role": "assistant", "content": "recent a"},
    ]

    # Case 2: more than 6 short turns that all fit in answer_history_tokens are preserved.
    fake.calls.clear()
    tid2 = await seed_turns([(f"q{i}", f"a{i}") for i in range(5)])
    prepared2 = await answers.prepare_exchange(
        db.slug, tid2, MessageRequest(content="太陽能"), auto_title=False
    )
    await answers.answer(prepared2)
    plan_call = next(turns for system, turns in fake.calls if system == PLAN_SYSTEM)
    answer_call = next(turns for system, turns in fake.calls if system == SYSTEM)
    plan_history = json.loads(plan_call[0].content)["conversation"]
    assert len(plan_history) == 10
    assert plan_history == [t.model_dump() for t in answer_call[:-1]]

    # Case 3: an oversize latest turn leaves an empty window; planner works from question alone.
    fake.calls.clear()
    oversize_reply = "oversized reply " * 160
    assert estimate_tokens(oversize_reply) > settings.answer_history_tokens
    tid3 = await seed_turns([("q1", oversize_reply)])
    prepared3 = await answers.prepare_exchange(
        db.slug, tid3, MessageRequest(content="太陽能"), auto_title=False
    )
    await answers.answer(prepared3)
    plan_call = next(turns for system, turns in fake.calls if system == PLAN_SYSTEM)
    answer_call = next(turns for system, turns in fake.calls if system == SYSTEM)
    assert json.loads(plan_call[0].content)["conversation"] == []
    assert answer_call[:-1] == []

    # Direct planner calls with an empty resulting window also skip unnecessary translation/ids.
    fake.calls.clear()
    planner = SearchPlanner(db.registry, profiles, settings)
    oversize_history = [Turn(role="user", content="oversized question " * 160)]
    same_lang = await planner.plan(
        db.slug, SearchRequest(query="Solar panels"), history=oversize_history
    )
    assert same_lang.status == "skipped"
    assert same_lang.reason == "sources_match_question_language"
    assert not fake.calls
    ident = await planner.plan(db.slug, SearchRequest(query="ORA-51962"), history=oversize_history)
    assert ident.status == "skipped"
    assert ident.reason == "identifier_only"
    assert not fake.calls


async def test_multi_sentence_marker_range_covers_all_claims(
    db: Sandbox, profiles: Profiles, monkeypatch
) -> None:
    from glm.pages.service import alias_map, validate_page_draft

    source_text = "Alpha is blue. Beta is red."
    records = await seed(db.registry, db.slug, [("Colors", source_text)])
    source_id = records[0][0].id

    class MultiClaimModel(FakeModel):
        async def stream(self, system: str, turns: list[Turn], options: Options):
            if system.startswith("Title"):
                yield Delta("Colors")
                yield Final("Colors", "end_turn")
                return
            reply = (
                "Alpha is blue.[1] Beta is red.[1]\n"
                '<glm-meta>{"evidence":"grounded","gap":null,'
                '"quotes":[{"marker":1,"quote":"Alpha is blue."}],'
                '"suggestions":[]}</glm-meta>'
            )
            yield Delta(reply)
            yield Final(reply, "end_turn")

    monkeypatch.setattr(profiles, "build", lambda _: MultiClaimModel())
    answers = Answers(db.registry, profiles, AnswerSettings(answer_search_k=1))
    tid = await thread(db)
    ex = await answers.answer(
        await answers.prepare_exchange(
            db.slug,
            tid,
            MessageRequest(content="Alpha blue", context_mode="full"),
            auto_title=False,
        )
    )
    msg = ex.assistant_message
    assert msg.evidence == "grounded"
    assert len(msg.citations) == 1
    assert msg.citations[0].quote == source_text
    assert (msg.citations[0].char_start, msg.citations[0].char_end) == (0, len(source_text))
    async with db.connection() as conn:
        stored = await chat.get_message(conn, msg.id)
        assert stored is not None
        assert stored.citations[0].quote == source_text
        assert (
            await chunks.read_range(
                conn, source_id, 1, stored.citations[0].char_start, stored.citations[0].char_end
            )
            == source_text
        )

    # Also test validate directly across single-sentence, unclear multi-sentence,
    # non-overlapping quote+narrow, Chinese sentences, and Page draft aliases.
    long_text = (
        "Opening note. Alpha is blue and cyan. Middle sentence. Beta is red. Closing remark."
    )
    await seed(db.registry, db.slug, [("Extended", long_text)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Alpha"))).hits
    long_hit = [h for h in hits if h.chunk.text == long_text]
    assert len(long_hit) == 1

    def run_validate(content: str, quotes: list[dict[str, object]], *, zh: bool = False) -> Message:
        m = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(m, long_hit, {"evidence": "grounded", "quotes": quotes}, zh)
        return m

    # One sentence using a marker (even repeated): verified quote decides as today.
    m_single = run_validate(
        "Alpha is blue.[1]",
        [{"marker": 1, "quote": "Alpha is blue"}],
    )
    assert m_single.citations[0].quote == "Alpha is blue"

    m_single_repeat = run_validate(
        "Alpha is blue.[1][1]",
        [{"marker": 1, "quote": "Alpha is blue"}],
    )
    assert m_single_repeat.citations[0].quote == "Alpha is blue"

    # Two sentences with an unclear match on one sentence fall back to the whole passage.
    m_unclear = run_validate(
        "Alpha is blue.[1] Unmatched second claim here.[1]",
        [{"marker": 1, "quote": "Alpha is blue"}],
    )
    assert m_unclear.citations[0].quote == long_text

    # Two sentences where verified quote lies beyond the matched sentences still span all of them.
    m_union = run_validate(
        "Alpha is blue and cyan.[1] Beta is red.[1]",
        [{"marker": 1, "quote": "Closing remark."}],
    )
    expected_union = "Alpha is blue and cyan. Middle sentence. Beta is red. Closing remark."
    assert m_union.citations[0].quote == expected_union

    # Chinese multi-sentence claims with one verified quote cover all sentences using [1].
    zh_text = "甲為藍色。乙為紅色。丙為綠色。"
    await seed(db.registry, db.slug, [("中文", zh_text)])
    zh_hits = [
        h
        for h in (await search(db.registry, db.slug, SearchRequest(query="甲為藍色"))).hits
        if h.chunk.text == zh_text
    ]
    assert len(zh_hits) == 1
    m_zh = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="甲為藍色。[1] 丙為綠色。[1]",
        created_at=now(),
    )
    validate(
        m_zh,
        zh_hits,
        {"evidence": "grounded", "quotes": [{"marker": 1, "quote": "甲為藍色。"}]},
        True,
    )
    assert m_zh.citations[0].quote == zh_text

    # Page drafts using [[P1]] across multiple sentences share the same validate behavior.
    page_msg = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="",
        created_at=now(),
    )
    validate_page_draft(
        page_msg,
        "Alpha is blue and cyan. [[P1]]\nBeta is red. [[P1]]",
        alias_map(long_hit),
        long_hit,
        {"evidence": "grounded", "quotes": [{"marker": 1, "quote": "Alpha is blue and cyan."}]},
        False,
    )
    assert page_msg.citations[0].quote == "Alpha is blue and cyan. Middle sentence. Beta is red."


async def test_newline_and_mid_sentence_markers_cover_each_full_sentence(db: Sandbox) -> None:
    """C2b: a marker on the next line, or mid-sentence, still extends the citation range."""
    from glm.pages.service import alias_map, validate_page_draft

    colors = "Alpha is blue. Beta is red. Gamma is green. Delta is yellow."
    notes = "Intro note. Beta is red. Gamma is green. The source says nothing useful."
    await seed(db.registry, db.slug, [("Colors", colors), ("Notes", notes)])
    found = (await search(db.registry, db.slug, SearchRequest(query="Gamma is green"))).hits
    color_hit = next(h for h in found if h.chunk.text == colors)
    note_hit = next(h for h in found if h.chunk.text == notes)
    tid = await thread(db)

    def run(content: str, hit: Hit, quotes: list[dict[str, object]]) -> Message:
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(
            message,
            [hit],
            {"evidence": "grounded", "quotes": quotes},
            False,
        )
        return message

    newline = "Beta is red. [1]\n[1] Gamma is green and documented."
    marked = run(newline, color_hit, [{"marker": 1, "quote": "Beta is red."}])
    assert marked.evidence == "grounded"
    assert marked.citations[0].quote == "Beta is red. Gamma is green."

    page = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="",
        created_at=now(),
    )
    validate_page_draft(
        page,
        "Beta is red. [[P1]]\n[[P1]] Gamma is green and documented.",
        alias_map([color_hit]),
        [color_hit],
        {"evidence": "grounded", "quotes": [{"marker": 1, "quote": "Beta is red."}]},
        False,
    )
    assert page.citations[0].quote == "Beta is red. Gamma is green."

    mid = run(
        "The source says [1] Beta is red. Another source says [1] Gamma is green.",
        note_hit,
        [],
    )
    assert mid.citations[0].quote == notes


async def test_short_derived_marker_blocks_grounded(db: Sandbox) -> None:
    """C5b: a derived marker on a one-term sentence still keeps the answer from grounded."""
    from glm.pages.renderer import Renderer
    from glm.pages.service import alias_map, judge_page_evidence, validate_page_draft

    orig = await seed(db.registry, db.slug, [("Primary", "Alpha is blue."), ("中文", "甲為藍色。")])
    orig_en, orig_zh = orig[0][0].id, orig[1][0].id
    embedder = FakeEmbedder()
    async with db.connection() as conn, transaction(conn):
        der = await sources.create(
            conn, SourceCreate(kind="note", provenance="derived", title="Derived Note")
        )
        der_text = "Beta is red."
        await sources.add_version(
            conn,
            der.id,
            der_text,
            [ChunkInput(text_content=der_text, char_start=0, char_end=len(der_text))],
            embeddings=await embedder.embed_documents([der_text]),
        )
        cur = await sources.create(
            conn, SourceCreate(kind="note", provenance="derived", title="Curated Note")
        )
        cur_text = "乙為紅色。"
        await sources.add_version(
            conn,
            cur.id,
            cur_text,
            [ChunkInput(text_content=cur_text, char_start=0, char_end=len(cur_text))],
            embeddings=await embedder.embed_documents([cur_text]),
        )
        await sources.set_approval(conn, cur.id, 1, "user:owner", "owner")

    found = []
    for query in ("Alpha is blue", "Beta is red", "甲為藍色", "乙為紅色"):
        found.extend((await search(db.registry, db.slug, SearchRequest(query=query))).hits)
    by_id = {hit.source.id: hit for hit in found}
    en_hits = [by_id[orig_en], by_id[der.id]]
    zh_hits = [by_id[orig_zh], by_id[cur.id]]
    tid = await thread(db)
    en_gap = "Part of the answer cites derived content, and the original sources decide."
    zh_gap = "回答中有部分內容引用衍生內容，仍須以原始來源為準。"

    def run(content: str, hits: list[Hit], *, zh: bool) -> Message:
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "grounded", "quotes": []}, zh)
        return message

    english = run("Alpha is blue.[1] Noted.[2]", en_hits, zh=False)
    assert (english.evidence, english.gap_code, english.gap) == (
        "partial",
        "derived_support",
        en_gap,
    )

    chinese = run("甲為藍色。[1] 同意。[2]", zh_hits, zh=True)
    assert (chinese.evidence, chinese.gap_code, chinese.gap) == (
        "partial",
        "derived_support",
        zh_gap,
    )

    draft = "# Colors\n## Detail\nAlpha is blue. [[P1]]\nNoted. [[P2]]\n"
    aliases = alias_map(en_hits)
    renderer = Renderer()
    assert await renderer.check() is None
    rendered = await renderer.render(draft, aliases)
    assert rendered["ok"]
    assert [(unit["text"], unit["aliases"]) for unit in rendered["prose_units"]] == [
        ("Alpha is blue.", ["P1"]),
        ("Noted.", ["P2"]),
    ]
    page = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="",
        created_at=now(),
    )
    validate_page_draft(page, draft, aliases, en_hits, {"evidence": "grounded"}, False)
    judge_page_evidence(page, rendered, aliases, {"evidence": "grounded"}, False)
    assert (page.evidence, page.gap_code, page.gap) == (
        "partial",
        "derived_support",
        en_gap,
    )


async def test_mixed_original_and_derived_markers_are_not_grounded(
    db: Sandbox, profiles: Profiles, monkeypatch
) -> None:
    from glm.answer import prompt as answer_prompt
    from glm.pages import prompt as pages_prompt
    from glm.pages.renderer import Renderer
    from glm.pages.service import PageAnswers, alias_map, judge_page_evidence, validate_page_draft

    orig_records = await seed(db.registry, db.slug, [("Primary", "Alpha is blue.")])
    orig_id = orig_records[0][0].id
    embedder = FakeEmbedder()
    async with db.connection() as conn, transaction(conn):
        der_src = await sources.create(
            conn, SourceCreate(kind="note", provenance="derived", title="Derived Note")
        )
        der_text = "Beta is red."
        await sources.add_version(
            conn,
            der_src.id,
            der_text,
            [ChunkInput(text_content=der_text, char_start=0, char_end=len(der_text))],
            embeddings=await embedder.embed_documents([der_text]),
        )
        cur_src = await sources.create(
            conn, SourceCreate(kind="note", provenance="derived", title="Curated Note")
        )
        cur_text = "Gamma is green."
        await sources.add_version(
            conn,
            cur_src.id,
            cur_text,
            [ChunkInput(text_content=cur_text, char_start=0, char_end=len(cur_text))],
            embeddings=await embedder.embed_documents([cur_text]),
        )
        await sources.set_approval(conn, cur_src.id, 1, "user:owner", "owner")

    reply_to_send = ""

    class MixedModel(FakeModel):
        async def stream(self, system: str, turns: list[Turn], options: Options):
            if system.startswith("Title"):
                yield Delta("Colors")
                yield Final("Colors", "end_turn")
                return
            yield Delta(reply_to_send)
            yield Final(reply_to_send, "end_turn")

    monkeypatch.setattr(profiles, "build", lambda _: MixedModel())
    answers = Answers(db.registry, profiles)
    tid = await thread(db)

    # 1. Markdown: sentence mixing original [1] and unapproved derived [2] cannot be grounded.
    reply_to_send = (
        "Alpha is blue and Beta is red.[1][2]\n"
        '<glm-meta>{"evidence":"grounded","gap":null,'
        '"quotes":[{"marker":1,"quote":"Alpha is blue."},{"marker":2,"quote":"Beta is red."}],'
        '"suggestions":[]}</glm-meta>'
    )
    ex_en = await answers.answer(
        await answers.prepare_exchange(
            db.slug,
            tid,
            MessageRequest(
                content="Alpha and Beta",
                source_ids=[orig_id, der_src.id],
                context_mode="full",
            ),
            auto_title=False,
        )
    )
    msg_en = ex_en.assistant_message
    expected_en_gap = "Part of the answer cites derived content, and the original sources decide."
    assert msg_en.evidence == "partial"
    assert msg_en.gap_code == "derived_support"
    assert msg_en.gap == expected_en_gap
    assert msg_en.support == "original"
    async with db.connection() as conn:
        stored_en = await chat.get_message(conn, msg_en.id)
        assert stored_en.evidence == "partial"
        assert stored_en.gap_code == "derived_support"
        assert stored_en.gap == msg_en.gap

    # 2. Chinese Markdown: sentence mixing original [1] and approved curated [2] gets ZH gap.
    reply_to_send = (
        "甲為藍色且丙為綠色。[1][2]\n"
        '<glm-meta>{"evidence":"grounded","gap":null,"suggestions":[]}</glm-meta>'
    )
    ex_zh = await answers.answer(
        await answers.prepare_exchange(
            db.slug,
            tid,
            MessageRequest(
                content="甲與丙的顏色？",
                source_ids=[orig_id, cur_src.id],
                context_mode="full",
            ),
            auto_title=False,
        )
    )
    msg_zh = ex_zh.assistant_message
    assert msg_zh.evidence == "partial"
    assert msg_zh.gap_code == "derived_support"
    assert msg_zh.gap == "回答中有部分內容引用衍生內容，仍須以原始來源為準。"
    assert msg_zh.support == "original"

    # 3. Pages: rendered page mixing [[P1]][[P2]] in a prose unit or table cell uses the same rule.
    renderer = Renderer()
    assert await renderer.check() is None
    page_service = PageAnswers(answers, renderer)
    reply_to_send = (
        "# Colors\n"
        "## Mixed\n"
        "Alpha is blue and Beta is red. [[P1]][[P2]]\n"
        '<glm-meta>{"evidence":"grounded","gap":null,"suggestions":[]}</glm-meta>'
    )
    page_en = await page_service.answer(
        await page_service.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="Alpha and Beta",
                source_ids=[orig_id, der_src.id],
                context_mode="full",
                format="page",
            ),
        )
    )
    async with db.connection() as conn:
        stored_page = await chat.get_message(conn, page_en.assistant_message.id)
    assert stored_page.format == "page"
    assert stored_page.evidence == "partial"
    assert stored_page.gap_code == "derived_support"
    assert stored_page.gap == expected_en_gap
    assert stored_page.page is not None
    exported = await renderer.render(
        stored_page.content,
        stored_page.page["aliases"],
        lang="en",
        evidence=stored_page.evidence,
        gap=stored_page.gap,
        gap_code=stored_page.gap_code,
    )
    assert exported["ok"] and stored_page.gap in exported["html"]

    # 4. Page table cell mixing original [[P1]] and curated [[P2]] in Chinese.
    reply_to_send = (
        "# 顏色整理\n"
        "## 對照\n"
        "| 項目 | 說明 |\n"
        "|---|---|\n"
        "| 顏色 | 甲為藍色且丙為綠色 [[P1]][[P2]] |\n"
        '<glm-meta>{"evidence":"grounded","gap":null,"suggestions":[]}</glm-meta>'
    )
    page_zh = await page_service.answer(
        await page_service.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="甲與丙的顏色？",
                source_ids=[orig_id, cur_src.id],
                context_mode="full",
                format="page",
            ),
        )
    )
    async with db.connection() as conn:
        stored_page_zh = await chat.get_message(conn, page_zh.assistant_message.id)
    assert stored_page_zh.format == "page"
    assert stored_page_zh.evidence == "partial"
    assert stored_page_zh.gap_code == "derived_support"
    assert stored_page_zh.gap == "回答中有部分內容引用衍生內容，仍須以原始來源為準。"

    # 5. Edge cases on shared judge_evidence via validate and judge_page_evidence.
    hits = (await search(db.registry, db.slug, SearchRequest(query="Alpha Beta"))).hits
    orig_hit = next(h for h in hits if h.source.id == orig_id)
    der_hit = next(h for h in hits if h.source.id == der_src.id)
    cur_hit = next(h for h in hits if h.source.id == cur_src.id)
    pair = [orig_hit, der_hit]

    def check_md(content: str, meta: dict[str, object]) -> Message:
        m = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(m, pair, meta, False)
        return m

    # Derived marker in its own sentence (missing original marker) -> insufficient_evidence.
    m_sep = check_md("Alpha is blue.[1] Beta is red.[2]", {"evidence": "grounded"})
    assert m_sep.evidence == "partial" and m_sep.gap_code == "insufficient_evidence"

    # Mixed sentence plus uncited substantive sentence -> insufficient_evidence.
    m_uncited = check_md(
        "Alpha is blue and Beta is red.[1][2] Uncited extra fact.", {"evidence": "grounded"}
    )
    assert m_uncited.evidence == "partial" and m_uncited.gap_code == "insufficient_evidence"

    # Mixed sentence plus validation warning -> insufficient_evidence.
    m_warn = check_md("Alpha is blue and Beta is red.[1][2][99]", {"evidence": "grounded"})
    assert m_warn.evidence == "partial" and m_warn.gap_code == "insufficient_evidence"

    # Mixed sentence when model itself already marked partial (with or without gap).
    m_model_gap = check_md(
        "Alpha is blue and Beta is red.[1][2]",
        {"evidence": "partial", "gap": "No original source confirms Beta is red."},
    )
    assert m_model_gap.evidence == "partial"
    assert m_model_gap.gap == "No original source confirms Beta is red."
    assert m_model_gap.gap_code is None

    m_model_partial = check_md("Alpha is blue and Beta is red.[1][2]", {"evidence": "partial"})
    assert m_model_partial.evidence == "partial"
    assert m_model_partial.gap_code == "insufficient_evidence"

    # Page draft mixing [[P1]][[P2]] + uncited prose uses judge_page_evidence.
    aliases = alias_map([orig_hit, cur_hit])
    uncited_draft = (
        "# Cooling\n## Mixed\nAlpha is blue and Gamma is green. [[P1]][[P2]]\nUncited extra fact.\n"
    )
    rendered_uncited = await renderer.render(uncited_draft, aliases)
    assert rendered_uncited["ok"]
    p_uncited = Message(
        id=new_id(),
        thread_id=tid,
        role="assistant",
        status="completed",
        content="",
        created_at=now(),
    )
    validate_page_draft(
        p_uncited, uncited_draft, aliases, [orig_hit, cur_hit], {"evidence": "grounded"}, False
    )
    judge_page_evidence(p_uncited, rendered_uncited, aliases, {"evidence": "grounded"}, False)
    assert p_uncited.evidence == "partial" and p_uncited.gap_code == "insufficient_evidence"

    # 6. Prompts require citing original wherever it supports the claim and keeping derived
    # passages in their own sentences only when no original supports them.
    for sys_prompt in (answer_prompt.SYSTEM, pages_prompt.SYSTEM):
        lowered = sys_prompt.lower()
        assert "sentence of its own" in lowered
        assert "no original" in lowered


async def test_escaped_marker_and_leading_indented_code_stay_literal(
    db: Sandbox,
) -> None:
    """C3b: an escaped bracket is text, and a leading indented code block keeps its indent."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hit = next(
        item
        for item in (await search(db.registry, db.slug, SearchRequest(query="Trees cool"))).hits
        if item.chunk.text == passage
    )
    tid = await thread(db)

    def checked(content: str) -> Message:
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(message, [hit], {"evidence": "partial", "quotes": []}, False)
        return message

    escaped = checked("Escaped \\[1] and \\[2024] then real [1].")
    assert "\\[1]" in escaped.content and "\\[2024]" in escaped.content
    assert [item.marker for item in escaped.citations] == [1]
    rendered = channels_render.answer(escaped, "test", "en", "https://notebook.example")
    head = rendered.split("\n\n", 1)[0]
    assert head == "Escaped \\[1\\] and \\[2024\\] then real [1]."
    discord_body = Discord.body(rendered)["content"]
    assert discord_body.split("\n\n", 1)[0] == "Escaped \\[1\\] and \\[2024\\] then real [1]."

    indented = checked("    arr[1] is an index.\n\nReal fact [1].")
    assert indented.content.startswith("    arr[1] is an index.")
    assert [item.marker for item in indented.citations] == [1]
    indented_rendered = channels_render.answer(indented, "test", "en", "https://notebook.example")
    indented_body = indented_rendered.split("\n\n[1] ", 1)[0]
    assert indented_body.startswith("```")
    assert "arr[1] is an index." in indented_body
    assert "Real fact [1]." in indented_body
    indented_discord = Discord.body(indented_rendered)["content"]
    assert indented_discord.startswith("```")
    assert "arr[1] is an index." in indented_discord
    assert "Real fact [1]." in indented_discord


@pytest.mark.parametrize("table", [False, True])
async def test_c3c_raw_markers_survive_channel_parsing(db: Sandbox, table: bool) -> None:
    from glm.answer.citations import find_markers
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passages = [
        "Trees cool city streets by blocking solar radiation.",
        "Trees give shade to people walking on city streets.",
    ]
    await seed(db.registry, db.slug, [(f"Shade {i}", text) for i, text in enumerate(passages)])
    results = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    hits = [next(hit for hit in results if hit.chunk.text == text) for text in passages]
    if table:
        content = (
            "| Text |\n| --- |\n| [link [1]](https://example.test) "
            + r"\[1] then [1] |"
            + "\n\nOutside [1]."
        )
        expected = [1]
    else:
        content = r"&#91;2] then escaped \[1] then real [1] and [2]."
        expected = [1, 2]

    spans = find_markers(content, valid={1, 2})
    assert [span.marker for span in spans] == expected
    message = Message(
        id=new_id(),
        thread_id=await thread(db),
        role="assistant",
        status="completed",
        content=content,
        created_at=now(),
    )
    validate(message, hits, {"evidence": "partial", "quotes": []}, False)
    assert [citation.marker for citation in message.citations] == expected
    rendered = channels_render.answer(message, "test", "en", None)
    delivered = Discord.body(rendered)["content"]
    assert r"\[1\]" in rendered and r"\[1\]" in delivered
    if table:
        assert rendered.count(r"\[1\]") >= 3
        assert delivered.count(r"\[1\]") >= 3
        assert "Outside [1]." in delivered
    else:
        assert r"\[2\]" in rendered and r"\[2\]" in delivered
        assert "real [1] and [2]" in delivered


@pytest.mark.parametrize("blank", ["  ", "\t"])
async def test_c3c_blank_line_before_code_in_channel_and_discord(db: Sandbox, blank: str) -> None:
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    text = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", text)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    message = Message(
        id=new_id(),
        thread_id=await thread(db),
        role="assistant",
        status="completed",
        content=f"{blank}\n    arr[1] is an index.\n\nReal fact [1].",
        created_at=now(),
    )
    validate(message, hits, {"evidence": "partial", "quotes": []}, False)
    assert message.content.startswith("    arr[1] is an index.")
    assert [citation.marker for citation in message.citations] == [1]
    rendered = channels_render.answer(message, "test", "en", None)
    delivered = Discord.body(rendered)["content"]
    for result in (rendered, delivered):
        assert result.startswith("```")
        assert "arr[1] is an index." in result
        assert "Real fact [1]." in result


async def test_c3d_emphasis_and_link_definitions_match_find_markers(db: Sandbox) -> None:
    """A cited marker parses like the raw bracket, and a definition line stays text."""
    from glm.answer.citations import find_markers
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)

    def checked(content: str) -> Message:
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=content,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        return message

    emphasis = "a*[1]*b and c**[1]**d"
    assert [span.marker for span in find_markers(emphasis, valid={1})] == [1, 1]
    cited = channels_render.discord(emphasis, citation_markers={1})
    absent = channels_render.discord(emphasis, citation_markers=set())
    assert cited.replace("[1]", r"\[1\]") == absent
    message = checked(emphasis)
    rendered = channels_render.answer(message, "test", "en", None)
    delivered = Discord.body(rendered)["content"]
    for result in (rendered.split("\n\n", 1)[0], delivered.split("\n\n", 1)[0]):
        assert result.replace("[1]", r"\[1\]") == absent

    definition = "Alpha [1].\n\n[1]: https://example.com"
    definition_spans = [
        (span.start, span.end, span.marker) for span in find_markers(definition, valid={1})
    ]
    assert definition_spans == [(6, 9, 1)]
    defined = checked(definition)
    for result in (
        channels_render.answer(defined, "test", "en", None),
        Discord.body(channels_render.answer(defined, "test", "en", None))["content"],
    ):
        assert "Alpha [1]." in result
        assert r"\[1\]: https://example.com" in result

    reference = "[link [1]][ref] and [1].\n\n[ref]: https://example.com"
    assert [span.marker for span in find_markers(reference, valid={1})] == [1, 1]
    referred = checked(reference)
    for result in (
        channels_render.answer(referred, "test", "en", None),
        Discord.body(channels_render.answer(referred, "test", "en", None))["content"],
    ):
        assert "[link [1]]" in result or r"\[link [1]\]" in result
        assert "and [1]." in result
        assert r"\[ref\]: https://example.com" in result


async def test_c3e_placeholder_entities_stay_text_and_never_throw(db: Sandbox) -> None:
    """Character-reference brackets neither crash channel rendering nor forge citations."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)

    assert channels_render.discord("&#x27E6;0&#x27E7;", citation_markers=set()) == "⟦0⟧"
    assert channels_render.normalize_markdown("&#x27E6;0&#x27E7;", citation_markers=set()) == "⟦0⟧"
    assert channels_render.discord("&#x27E6;99&#x27E7; [1]", citation_markers={1}) == "⟦99⟧ [1]"
    for raw in ("&#x27E6;0&#x27E7; [1]", "&#x27e6;0&#x27e7; [1]", "&#10214;0&#10215; [1]"):
        assert channels_render.discord(raw, citation_markers={1}) == "⟦0⟧ [1]"
        assert channels_render.normalize_markdown(raw, citation_markers={1}) == "⟦0⟧ [1]"
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=raw,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        rendered = channels_render.answer(message, "test", "en", None)
        delivered = Discord.body(rendered)["content"]
        assert rendered.startswith("⟦0⟧ [1]\n\n")
        assert delivered.startswith("⟦0⟧ [1]\n\n")


async def test_c3e_unmatched_placeholders_restore_original_text(db: Sandbox) -> None:
    """Placeholders inside bare URLs, math, or link hrefs restore to their original text."""
    from glm.answer.citations import find_markers
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)

    prose = "See https://example.com/a[1] and $x [1] y$ and $$\ny [01] z\n$$."
    assert [(s.start, s.end, s.raw) for s in find_markers(prose, valid={1})] == [
        (25, 28, "[1]"),
        (36, 39, "[1]"),
        (52, 56, "[01]"),
    ]
    for rendered in (
        channels_render.discord(prose, citation_markers={1}),
        channels_render.normalize_markdown(prose, citation_markers={1}),
    ):
        assert "⟦" not in rendered and "⟧" not in rendered and "%E2%9F%A6" not in rendered
        assert "https://example.com/a[1]" in rendered
        assert "$x [1] y$" in rendered
        assert "y [01] z" in rendered

    link_collision = "[<https://example.com/[>](https://example.com/[1])"
    assert [(s.start, s.end, s.raw) for s in find_markers(link_collision, valid={1})] == [
        (46, 49, "[1]")
    ]
    assert channels_render.discord(link_collision, citation_markers={1}) == channels_render.discord(
        link_collision, citation_markers=set()
    )
    assert channels_render.normalize_markdown(
        link_collision, citation_markers={1}
    ) == channels_render.normalize_markdown(link_collision, citation_markers=set())
    for raw in (prose, link_collision):
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=raw,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        rendered = channels_render.answer(message, "test", "en", None)
        delivered = Discord.body(rendered)["content"]
        for out in (rendered, delivered):
            assert "⟦" not in out and "⟧" not in out and "%E2%9F%A6" not in out
            assert "%E2%9F%A7" not in out


async def test_c3_markers_ignore_code_leave_out_of_range_as_text_and_align_renderers(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3 step 1: code stays literal, out-of-range markers stay text, all paths agree."""
    from glm.answer.citations import judge_evidence
    from glm.answer.prompt import SYSTEM as ANSWER_SYSTEM
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord
    from glm.mcp import render as mcp_render
    from glm.notes.from_answer import from_answer
    from glm.openai_compat.service import CitationStream, public_message
    from glm.pages.service import plain as page_plain

    await seed(
        db.registry,
        db.slug,
        [("Urban Shade", "Trees cool city streets by blocking solar radiation. Extra note.")],
    )

    class ScriptedC3Model(FakeModel):
        def __init__(self, body: str, meta: str) -> None:
            self.body = body
            self.meta = meta

        async def stream(self, system, turns, options):
            yield Delta(self.body)
            yield Delta(f"<glm-meta>{self.meta}</glm-meta>")
            yield Final(self.body, "end_turn")

    # 1. Code-only [1] and [999] must neither create citations nor raise invalid_citation warnings.
    code_body = (
        "Array example `arr[1]` and `` `mat[1]` ``.\n\n"
        "```python\n"
        "value = arr[1] + other[999]\n"
        "```\n\n"
        "    indented = arr[1] + other[0]\n\n"
        "Uncited summary."
    )
    monkeypatch.setattr(
        profiles,
        "build",
        lambda p: ScriptedC3Model(code_body, '{"evidence":"grounded","quotes":[]}'),
    )
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    code_result = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="city streets"))
    )
    code_msg = code_result.assistant_message
    assert code_msg.citations == []
    assert code_msg.evidence == "none"
    assert not any(w.code == "invalid_citation" for w in code_msg.warning_details)

    # 2. Out-of-range [999], [0], [2024] stay verbatim in text with a left-as-text warning.
    mixed_body = (
        "Trees cool streets [1]. Year [2024] and index [0] and unknown [999] stay.\n\n"
        "[2024] Was a warm year.\n\n"
        "Code `arr[1]` and [link [1]](https://example.org) stay literal.\n\n"
        "```python\n"
        "x = a[1]\n"
        "```"
    )
    monkeypatch.setattr(
        profiles,
        "build",
        lambda p: ScriptedC3Model(
            mixed_body,
            '{"evidence":"grounded","quotes":[{"marker":1,"quote":"Trees cool city streets"}]}',
        ),
    )
    mixed_result = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="city streets"))
    )
    msg = mixed_result.assistant_message
    assert [c.marker for c in msg.citations] == [1]
    for preserved in ("[2024]", "[0]", "[999]", "`arr[1]`", "[link [1]](https://example.org)"):
        assert preserved in msg.content
    assert "[2024] Was a warm year." in msg.content
    invalid_warnings = [w for w in msg.warning_details if w.code == "invalid_citation"]
    assert {w.marker for w in invalid_warnings} == {0, 999, 2024}
    assert all(
        "left" in w.detail.lower() and "as text" in w.detail.lower() for w in invalid_warnings
    )
    assert msg.evidence == "partial"

    # 3. judge_evidence ignores [1] inside code spans and treats [2024] as text.
    probe = msg.model_copy(deep=True)
    probe.content = "Code `arr[1]` has no citation."
    probe.warnings = []
    probe.warning_details = []
    judge_evidence(probe, {"evidence": "grounded"}, False)
    assert probe.evidence != "grounded"

    # 4. Exports (from_answer), Channels, Discord.body, MCP, OpenAI compat, and Pages plain agree.
    note_md = from_answer(msg, "test")
    assert "`arr[1]`" in note_md
    assert "x = a[1]" in note_md
    assert "[link [1]](https://example.org)" in note_md
    assert "Year [2024] and index [0] and unknown [999] stay." in note_md
    assert "Trees cool streets [1](/n/test/passage?" in note_md

    ch_ans = channels_render.answer(msg, "test", "en", "https://notebook.example")
    d_body = Discord.body(ch_ans)
    assert "\\[2024\\]" in d_body["content"] and "Was a warm year." in d_body["content"]
    assert "Was a warm year." not in d_body["embeds"][0]["description"]
    assert "[999]" in channels_render.plain(ch_ans)

    mcp_txt = mcp_render.ask(
        {
            "answer": msg.content,
            "evidence": msg.evidence,
            "citations": [c.model_dump(mode="json") for c in msg.citations],
        }
    )
    assert "[2024]" in mcp_txt and "[999]" in mcp_txt

    oai = public_message(msg, "test")
    assert "[2024]" in oai["content"] and "[999]" in oai["content"]

    assert (
        page_plain("Code `[[P1]]` and real [[P1]].", {"P1": {"marker": 1}})
        == "Code `[[P1]]` and real [1]."
    )

    # 5. OpenAI streaming keeps out-of-range markers as text and leaves code spans verbatim.
    stream = CitationStream()
    stream.passages = 2
    stream_src = "Valid [02], code `[01]`, out [999], bad [0]."
    streamed = stream.feed(stream_src)
    expected = "Valid [02], code `[01]`, out [999], bad [0]."
    assert expected.startswith(streamed)
    assert streamed + stream.rest(expected) == expected

    # 6. Prompt instructs using [n] only to cite passage n and putting others in backticks.
    lowered_prompt = ANSWER_SYSTEM.lower()
    assert "[n] only to cite passage n" in lowered_prompt
    assert "backticks" in lowered_prompt


async def test_c3f_padded_marker_is_stored_as_written_and_shown_by_number(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3f: [01] stays as written, cites 1, and both places show that number."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord
    from glm.mcp import render as mcp_render
    from glm.notes.from_answer import from_answer
    from glm.openai_compat.service import public_message

    await seed(
        db.registry,
        db.slug,
        [("Urban Shade", "Trees cool city streets by blocking solar radiation. Extra note.")],
    )

    class Scripted(FakeModel):
        def __init__(self, body: str, meta: str) -> None:
            self.body = body
            self.meta = meta

        async def stream(self, system, turns, options):
            yield Delta(self.body + f"\n<glm-meta>{self.meta}</glm-meta>")
            yield Final(self.body, "end_turn")

    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    cited = '{"evidence":"grounded","quotes":[{"marker":1,"quote":"Trees cool city streets"}]}'
    bare = '{"evidence":"none","quotes":[]}'

    async def ask(body: str, meta: str):
        monkeypatch.setattr(profiles, "build", lambda p: Scripted(body, meta))
        result = await answers.answer(
            await answers.prepare(db.slug, tid, MessageRequest(content="city streets"))
        )
        async with db.registry.connection(db.slug) as conn:
            return await chat.get_message(conn, result.assistant_message.id)

    prose = "A [01] and [1]."
    msg = await ask(prose, cited)
    assert msg.content == prose
    assert [c.marker for c in msg.citations] == [1]
    dumped = msg.model_dump(mode="json")
    assert dumped["markers"] == [
        {"marker": 1, "start": 2, "end": 6},
        {"marker": 1, "start": 11, "end": 14},
    ]
    assert msg.content[2:6] == "[01]"
    assert msg.content[11:14] == "[1]"

    marker_set = {c.marker for c in msg.citations}
    for shown in (
        channels_render.discord(msg.content, citation_markers=marker_set),
        channels_render.normalize_markdown(msg.content, citation_markers=marker_set),
        channels_render.plain(msg.content),
        channels_render.telegram(msg.content)[0],
    ):
        assert shown == prose

    delivered = channels_render.answer(msg, db.slug, "en", "https://notebook.example")
    assert delivered.startswith(prose)
    assert "[1] Urban Shade" in delivered
    for shown in (
        channels_render.plain(delivered),
        channels_render.telegram(delivered)[0],
        channels_render.discord(delivered),
        channels_render.normalize_markdown(delivered),
    ):
        assert prose in shown
        assert "[1] Urban Shade" in shown
    discord_body = Discord.body(delivered)
    assert prose in discord_body["content"]
    assert "[1] Urban Shade" in discord_body["embeds"][0]["description"]

    note = from_answer(msg, db.slug)
    assert note.count(f"[1](/n/{db.slug}/passage?") == 2
    opened = public_message(msg, db.slug)
    assert opened["content"].startswith(prose)
    assert "[1] Urban Shade" in opened["content"]
    mcp_text = mcp_render.ask(
        {
            "answer": msg.content,
            "evidence": msg.evidence,
            "citations": [c.model_dump(mode="json") for c in msg.citations],
        }
    )
    assert mcp_text.startswith(prose)
    assert any(line.startswith("[1] ") and "Urban Shade" in line for line in mcp_text.splitlines())

    untouched = (
        "See `a [01]` please.",
        "| [01] |\n| --- |\n| x |",
        "See \\[01] please.",
    )
    for body in untouched:
        plain_msg = await ask(body, bare)
        assert plain_msg.content == body
        assert plain_msg.citations == []
        assert plain_msg.model_dump(mode="json")["markers"] == []
        for shown in (
            channels_render.plain(plain_msg.content),
            channels_render.telegram(plain_msg.content)[0],
            channels_render.discord(plain_msg.content),
            channels_render.normalize_markdown(plain_msg.content),
            channels_render.answer(plain_msg, db.slug, "en", "https://notebook.example"),
        ):
            assert "01" in shown
            assert "[1]" not in shown
        delivered_plain = channels_render.answer(
            plain_msg, db.slug, "en", "https://notebook.example"
        )
        discord_plain = Discord.body(delivered_plain)
        assert "embeds" not in discord_plain
        assert "01" in discord_plain["content"]
        assert "[1]" not in discord_plain["content"]
        opened_plain = public_message(plain_msg, db.slug)
        assert opened_plain["content"].startswith(body)
        assert "[1]" not in opened_plain["content"]
        mcp_plain = mcp_render.ask(
            {
                "answer": plain_msg.content,
                "evidence": plain_msg.evidence,
                "citations": [],
            }
        )
        assert body in mcp_plain
        assert "[1]" not in mcp_plain


async def test_c3f_percent_encoded_placeholder_stays_as_written(db: Sandbox) -> None:
    """A model-written form of the channel placeholder is shown as that text."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)
    opening = "\u27e6"
    # source, what discord and normalize show when [1] is a citation, what plain shows.
    # The review's four inputs, then one message that holds the default prefix as written,
    # as a character reference, and percent-encoded (including the encoding of a longer prefix).
    cases = (
        (
            "See %E2%9F%A60%E2%9F%A7 and [1].",
            "See %E2%9F%A60%E2%9F%A7 and [1].",
            "See %E2%9F%A60%E2%9F%A7 and [1].",
        ),
        (
            "See %e2%9f%a60%e2%9f%a7 and [1].",
            "See %e2%9f%a60%e2%9f%a7 and [1].",
            "See %e2%9f%a60%e2%9f%a7 and [1].",
        ),
        (
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
        ),
        (
            "code `%E2%9F%A60%E2%9F%A7` and [1]",
            "code `%E2%9F%A60%E2%9F%A7` and [1]",
            "code %E2%9F%A60%E2%9F%A7 and [1]",
        ),
        (
            f"Hold {opening}0\u27e7, &#x27E6;0&#x27E7;, %E2%9F%A60%E2%9F%A7 "
            f"and %E2%9F%A6%E2%9F%A60%E2%9F%A7 beside [1].",
            f"Hold {opening}0\u27e7, {opening}0\u27e7, %E2%9F%A60%E2%9F%A7 "
            f"and %E2%9F%A6%E2%9F%A60%E2%9F%A7 beside [1].",
            f"Hold {opening}0\u27e7, {opening}0\u27e7, %E2%9F%A60%E2%9F%A7 "
            f"and %E2%9F%A6%E2%9F%A60%E2%9F%A7 beside [1].",
        ),
        (
            "Hold &#37;E2%9F%A60%E2%9F%A7 beside [1].",
            "Hold %E2%9F%A60%E2%9F%A7 beside [1].",
            "Hold %E2%9F%A60%E2%9F%A7 beside [1].",
        ),
    )
    for source, cited, plain_text in cases:
        for markers in ({1}, set(), None):
            discord = channels_render.discord(source, citation_markers=markers)
            normal = channels_render.normalize_markdown(source, citation_markers=markers)
            if markers == set():
                escaped = cited.replace("[1]", r"\[1\]")
                assert discord == escaped
                assert normal == escaped
            else:
                assert discord == cited
                assert normal == cited
        assert channels_render.plain(source) == plain_text
        assert channels_render.telegram(source)[0] == plain_text
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=source,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        assert message.content == source
        assert [citation.marker for citation in message.citations] == [1]
        rendered = channels_render.answer(message, db.slug, "en", None)
        assert rendered.startswith(cited)
        delivered = Discord.body(rendered)
        assert delivered["content"].startswith(cited)
        assert "%5B1%5D" not in rendered
        assert "%5B1%5D" not in delivered["content"]
        for shown in (
            channels_render.plain(rendered),
            channels_render.telegram(rendered)[0],
        ):
            assert plain_text in shown
            assert "%5B1%5D" not in shown
        for shown in (
            channels_render.discord(rendered),
            channels_render.normalize_markdown(rendered),
        ):
            assert cited in shown
            assert "%5B1%5D" not in shown


def _label_and_destination(plain_text: str) -> tuple[str, str]:
    """Split `label (destination) [1]` as `plain` renders a link or an image."""
    body = plain_text.removesuffix(" [1]")
    assert body != plain_text
    label, wrapped = body.rsplit(" (", 1)
    return label, wrapped.removesuffix(")")


async def test_c3g_c3e_finding_2_inputs_stay_as_written(db: Sandbox) -> None:
    """The four inputs of C3e's finding 2 stay as written, and [1] keeps its reference."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)
    # source, what discord and normalize show, what plain and telegram show.
    cases = (
        (
            "See %E2%9F%A60%E2%9F%A7 and [1].",
            "See %E2%9F%A60%E2%9F%A7 and [1].",
            "See %E2%9F%A60%E2%9F%A7 and [1].",
        ),
        (
            "See %e2%9f%a60%e2%9f%a7 and [1].",
            "See %e2%9f%a60%e2%9f%a7 and [1].",
            "See %e2%9f%a60%e2%9f%a7 and [1].",
        ),
        (
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
            "https://example.com/%E2%9F%A60%E2%9F%A7 [1]",
        ),
        (
            "code `%E2%9F%A60%E2%9F%A7` and [1]",
            "code `%E2%9F%A60%E2%9F%A7` and [1]",
            "code %E2%9F%A60%E2%9F%A7 and [1]",
        ),
    )
    for source, cited, plain_text in cases:
        assert channels_render.plain(source) == plain_text
        assert channels_render.telegram(source)[0] == plain_text
        assert channels_render.discord(source, citation_markers={1}) == cited
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=source,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        assert [citation.marker for citation in message.citations] == [1]
        rendered = channels_render.answer(message, db.slug, "en", None)
        assert rendered.startswith(cited)
        assert "[1] Shade" in rendered
        assert "%5B1%5D" not in rendered
        delivered = Discord.body(rendered)
        assert delivered["content"].startswith(cited)
        assert "%5B1%5D" not in delivered["content"]
        assert "[1] Shade" in delivered["embeds"][0]["description"]


async def test_c3g_mixed_link_encodings_read_as_plain(db: Sandbox) -> None:
    """A mixed ⟦ and %E2%9F%A6 in a link destination stays the text plain renders."""
    from glm.channels import render as channels_render
    from glm.channels.adapters.discord import Discord

    passage = "Trees cool city streets by blocking solar radiation."
    await seed(db.registry, db.slug, [("Shade", passage)])
    hits = (await search(db.registry, db.slug, SearchRequest(query="Trees city streets"))).hits
    tid = await thread(db)
    sources = (
        "[link](https://example.com/\u27e6%E2%9F%A60%E2%9F%A7) [1]",
        "[link](https://example.com/%E2%9F%A6\u27e60%E2%9F%A7) [1]",
        "[link](https://example.com/&#x27e6;%E2%9F%A60%E2%9F%A7) [1]",
        "[link](https://example.com/\u27e6%e2%9f%a60%e2%9f%a7) [1]",
        "![alt](https://example.com/\u27e6%E2%9F%A60%E2%9F%A7) [1]",
        "<https://example.com/\u27e6%E2%9F%A60%E2%9F%A7> [1]",
    )
    mismatches: list[str] = []
    for source in sources:
        plain_text = channels_render.plain(source)
        label, destination = _label_and_destination(plain_text)
        assert "%5B1%5D" not in plain_text
        telegram_text, telegram_entities = channels_render.telegram(source)
        assert label in telegram_text and "[1]" in telegram_text
        link_urls = [
            entity["url"] for entity in telegram_entities if entity.get("type") == "text_link"
        ]
        if link_urls:
            assert destination in link_urls
        else:
            assert destination in telegram_text
        discord_text = channels_render.discord(source, citation_markers={1})
        if discord_text != plain_text:
            mismatches.append(f"discord {source!r}\n  got {discord_text!r}\n  plain {plain_text!r}")
        message = Message(
            id=new_id(),
            thread_id=tid,
            role="assistant",
            status="completed",
            content=source,
            created_at=now(),
        )
        validate(message, hits, {"evidence": "partial", "quotes": []}, False)
        assert [citation.marker for citation in message.citations] == [1]
        rendered = channels_render.answer(message, db.slug, "en", None)
        head = rendered.split("\n\n", 1)[0]
        if destination not in head or label not in head or "%5B1%5D" in head:
            mismatches.append(
                f"answer {source!r}\n  got {head!r}\n  label {label!r}\n  dest {destination!r}"
            )
        if "[1] Shade" not in rendered:
            mismatches.append(f"answer reference missing for {source!r}")
        delivered = Discord.body(rendered)
        body = delivered["content"]
        if destination not in body or label not in body or "%5B1%5D" in body:
            mismatches.append(
                f"Discord.body {source!r}\n  got {body!r}\n"
                f"  label {label!r}\n  dest {destination!r}"
            )
        embeds = delivered.get("embeds") or []
        description = embeds[0]["description"] if embeds else ""
        if "[1] Shade" not in description:
            mismatches.append(f"Discord.body reference missing for {source!r}: {description!r}")
    assert mismatches == []


def test_c3g_placeholder_nonce_redraws_when_the_message_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nonce the message holds is drawn again, and the next draw is the placeholder."""
    from glm.channels import render as channels_render

    held = "aaaaaaaaaaaaaaaa"
    other = "bbbbbbbbbbbbbbbb"
    planned = [held, other, held, other]
    calls: list[str] = []

    def draw() -> str:
        value = planned[len(calls)]
        calls.append(value)
        return value

    monkeypatch.setattr(channels_render, "_placeholder_nonce", draw)
    # The message holds the first draw. Using it would restore that text to [1].
    written = f"See %E2%9F%A6{held}0%E2%9F%A7 and [1]."
    rendered = channels_render.discord(written, citation_markers={1})
    assert calls == [held, other]
    assert rendered == f"See %E2%9F%A6{held}0%E2%9F%A7 and [1]."
    # The lower-cased message holds the first draw when the message has it in upper case.
    upper = f"See %E2%9F%A6{held.upper()}0%E2%9F%A7 and [1]."
    rendered_upper = channels_render.discord(upper, citation_markers={1})
    assert calls == [held, other, held, other]
    assert rendered_upper == f"See %E2%9F%A6{held.upper()}0%E2%9F%A7 and [1]."


def test_c3f_docs_describe_the_text_a_client_receives() -> None:
    """Content is the model's text; citations and markers carry the number."""
    from pathlib import Path

    docs = Path(__file__).resolve().parents[2] / "docs"
    answers = (docs / "api/answers.md").read_text(encoding="utf-8")
    compat = (docs / "api/openai-compat.md").read_text(encoding="utf-8")
    for path in docs.rglob("*.md"):
        body = path.read_text(encoding="utf-8")
        assert "normalization may be held" not in body, path
        assert "marker that needs normalization" not in body, path
    for name, text in (("answers", answers), ("openai-compat", compat)):
        assert "[01]" in text, name
        assert "model's text" in text, name
        assert "as written" in text, name
        assert "markers" in text, name
    assert "Accumulated deltas need not be a prefix" in answers
    assert "<glm-meta>" in answers
    assert "Clients must replace accumulated deltas" in answers
    assert "保留無效標記並記錄警告" in (docs.parent / "README.md").read_text(encoding="utf-8")
    assert "leaves invalid markers as text with a warning" in (
        docs.parent / "README.en.md"
    ).read_text(encoding="utf-8")
    assert "The stream is that text" in compat
    assert "glm_citations" in compat
