"""Contracts recorded at 3d2692e before merging the bilingual planning drafts."""

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from archive_support import fake_profiles, run_worker
from conftest import Sandbox
from pydantic import ValidationError
from typer.testing import CliRunner

from glm.answer.settings import AnswerSettings
from glm.cli.commands import source
from glm.db.sql import Connection, transaction
from glm.dto import SourceCreate
from glm.ingest import planning_language, service
from glm.llm.base import Final, Options, Turn
from glm.llm.fake import FakeModel
from glm.retrieve import planning
from glm.retrieve.types import SearchRequest
from glm.store import retrieval, sources

PREVIEW = "GLM_ANSWER_BILINGUAL_PREVIEW"
FIRST_TURN = "GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY"
MAIN_SHA256 = "664b8fb18292f9a13e33b12c3a74fa952aaf7393759dfef2260f7cc3339ac714"
EN = "Where is the 「燕鷗」 checklist stored?"
ZH = "「燕鷗」的檢查清單存在哪裡？"
ZH_WITH_EN = "「Paper Lantern」的檢查清單存在哪裡？"
EN_WITH_EN = "Where is the 「Paper Lantern」 checklist stored?"


@pytest.fixture(autouse=True)
def defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PREVIEW, raising=False)
    monkeypatch.delenv(FIRST_TURN, raising=False)


def test_preview_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = AnswerSettings()
    assert not settings.answer_bilingual_preview and not settings.answer_first_turn_translate_only
    monkeypatch.setenv(FIRST_TURN, "true")
    with pytest.raises(ValidationError, match=f"{FIRST_TURN} requires {PREVIEW}=true"):
        AnswerSettings()
    monkeypatch.setenv(PREVIEW, "true")
    settings = AnswerSettings()
    assert settings.answer_bilingual_preview and settings.answer_first_turn_translate_only


@pytest.mark.parametrize(
    "question,query,translation,main,preview",
    [
        (EN, EN, ZH, "translation_same_language", None),
        (EN, EN, "Checklist storage for 「燕鷗」?", None, "translation_same_language"),
        (ZH, ZH, EN, None, None),
        (ZH_WITH_EN, ZH_WITH_EN, EN_WITH_EN, None, None),
        (EN_WITH_EN, EN_WITH_EN, ZH_WITH_EN, None, None),
        ("UTC", "UTC", "UTC", None, None),
        ("AX-417", "AX-417", "AX-418", "protected_literal_changed", "protected_literal_changed"),
        ("Why now?", "Why now?", "為什麼是現在？", None, None),
        (
            "Why now?",
            "為什麼是現在？",
            "Why now?",
            "query_language_changed",
            "query_language_changed",
        ),
        (
            "Why now?",
            "Why now?",
            "Why today?",
            "translation_same_language",
            "translation_same_language",
        ),
        (
            "什麼時候？",
            "什麼時候？",
            "何時？",
            "translation_same_language",
            "translation_same_language",
        ),
        ("什麼時候？", "When?", "何時？", "query_language_changed", "query_language_changed"),
        (EN, EN, "檢查清單存在哪裡？", "protected_literal_changed", "protected_literal_changed"),
        (
            "Where is 燕鷗 stored today?",
            "Where is 燕鷗 stored today?",
            "燕鷗存在哪裡？",
            "translation_same_language",
            None,
        ),
        ("How does UTC work?", "How does UTC work?", "UTC 如何運作？", None, None),
        ("「燕鷗」", "「燕鷗」", "「燕鷗」", None, None),
    ],
)
def test_parse_plan(
    question: str, query: str, translation: str, main: str | None, preview: str | None
) -> None:
    raw = json.dumps({"query": query, "translation": translation})
    for enabled, expected in [(False, main), (True, preview)]:
        try:
            result = planning.parse_plan(raw, question, bilingual_preview=enabled)
        except planning.PlanValidationError as error:
            assert error.reason == expected
        else:
            assert expected is None
            assert (result.query, result.translation) == (query, translation)


def test_parse_plan_defaults_to_main_for_quoted_han() -> None:
    raw = json.dumps({"query": EN, "translation": ZH})
    with pytest.raises(planning.PlanValidationError) as error:
        planning.parse_plan(raw, EN)
    assert error.value.reason == "translation_same_language"


async def ready_note(db: Sandbox, text: str) -> str:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="note", title="Checklist", media_type="text/markdown"),
            text.encode(),
        )
        sid = created["source"]["id"]
    await run_worker(db.registry)
    async with db.connection() as conn:
        stored = await sources.get(conn, sid)
        assert stored is not None and stored.status == "ready"
        return stored.id


async def test_first_turn_expansion_without_preview(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ready_note(db, "The Paper Lantern checklist is stored in the supply cabinet.")
    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={ZH_WITH_EN: EN_WITH_EN})
    monkeypatch.setattr(profiles, "build", lambda _: model)
    planner = planning.SearchPlanner(db.registry, profiles)
    result = await planner.plan(
        db.slug, SearchRequest(query=ZH_WITH_EN), history=None, notebook_settings={}
    )
    assert result.status == "expanded"
    assert result.translation == EN_WITH_EN
    [(system, [turn])] = model.calls
    assert hashlib.sha256(system.encode()).hexdigest() == MAIN_SHA256
    assert json.loads(turn.content) == {"conversation": [], "question": ZH_WITH_EN}

    # Construction rejects this combination. The runtime guard must also cover
    # a later settings mutation, including the exact prompt sent to the model.
    planner.settings.answer_first_turn_translate_only = True
    forced = await planner.plan(
        db.slug, SearchRequest(query=ZH_WITH_EN), history=None, notebook_settings={}
    )
    assert forced.model_dump(exclude={"timing_ms"}) == result.model_dump(exclude={"timing_ms"})
    assert model.calls == [(system, [turn]), (system, [turn])]


async def test_first_turn_translation_with_preview(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ready_note(db, "The Paper Lantern checklist is stored in the supply cabinet.")
    profiles = fake_profiles(tmp_path)
    calls: list[tuple[str, list[Turn]]] = []

    class Translator:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncIterator[Final]:
            calls.append((system, turns))
            yield Final(EN_WITH_EN, "stop")

    monkeypatch.setattr(profiles, "build", lambda _: Translator())
    settings = AnswerSettings(answer_bilingual_preview=True, answer_first_turn_translate_only=True)
    planner = planning.SearchPlanner(db.registry, profiles, settings)
    result = await planner.plan(db.slug, SearchRequest(query=ZH_WITH_EN), notebook_settings={})
    [(system, [turn])] = calls
    assert system == planning.FIRST_TURN_TRANSLATION_SYSTEM.format(target="English")
    assert json.loads(turn.content) == {
        "conversation": [],
        "question": ZH_WITH_EN,
        "translation_language": "English",
    }
    assert result.status == "expanded"
    assert (result.query, result.translation) == (ZH_WITH_EN, EN_WITH_EN)


async def test_quoted_han_question_against_chinese_source(db: Sandbox) -> None:
    sid = await ready_note(db, "燕鷗的檢查清單放在北碼頭第三座藍色櫃內。")
    request = SearchRequest(query=EN, source_ids=[sid])
    for enabled in (False, True):
        planner = planning.SearchPlanner(
            db.registry, settings=AnswerSettings(answer_bilingual_preview=enabled)
        )
        assert await planner.needs_translation(db.slug, request) is enabled


async def test_planner_wire_format(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={EN: ZH, ZH_WITH_EN: EN_WITH_EN})
    monkeypatch.setattr(profiles, "build", lambda _: model)
    history = [Turn(role="user", content="Next?")]
    turns = [
        '{"conversation": [{"role": "user", "content": "Next?"}], '
        '"question": "Where is the 「燕鷗」 checklist stored?"}',
        '{"conversation": [{"role": "user", "content": "Next?"}], '
        '"question": "「Paper Lantern」的檢查清單存在哪裡？"}',
    ]
    for enabled in [False, True]:
        if enabled:
            monkeypatch.setenv(PREVIEW, "true")
        planner = planning.SearchPlanner(db.registry, profiles)
        model.calls.clear()
        results = [
            await planner.plan(db.slug, SearchRequest(query=q), history, {})
            for q in (EN, ZH_WITH_EN)
        ]
        assert len(model.calls) == 2
        if enabled:
            assert all(system == planning.PREVIEW_PLAN_SYSTEM for system, _ in model.calls)
            assert [r.translation for r in results] == [ZH, EN_WITH_EN]
            expected = [
                turns[0][:-1] + ', "translation_language": "Traditional Chinese (Taiwan)"}',
                turns[1][:-1] + ', "translation_language": "English"}',
            ]
        else:
            assert all(
                hashlib.sha256(s.encode()).hexdigest() == MAIN_SHA256 for s, _ in model.calls
            )
            assert results[0].reason == "translation_same_language"
            assert results[1].translation == EN_WITH_EN
            expected = turns
        assert [messages for _, messages in model.calls] == [
            [Turn(role="user", content=body)] for body in expected
        ]


MAIN_SQL = (
    """select count(*) total,
      coalesce(sum(case when ratio between 0.5 and 1 then 1 else 0 end),0) chinese,
      coalesce(sum(case when ratio between 0 and 0.1 then 1 else 0 end),0) non_chinese
      from (select json_value(s.metadata,'$.han_ratio' returning number null on error) ratio
            from sources s where s.enabled=1 and s.deleted_at is null """
    + "and s.provenance='original' "
)
SOURCE_FILTER = (
    "and s.id in (select value from json_table(:source_ids, '$[*]' "
    "columns(value varchar2(100) path '$'))) "
)
KIND_FILTER = (
    "and s.kind in (select value from json_table(:kinds, '$[*]' "
    "columns(value varchar2(100) path '$'))) and s.current_version is not null)"
)


async def test_language_sql_and_cache(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []
    rows = retrieval.rows

    async def record(conn: Connection, sql: str, binds: dict[str, Any]) -> list[dict[str, Any]]:
        statements.append(sql)
        return await rows(conn, sql, binds)

    monkeypatch.setattr(retrieval, "rows", record)
    for enabled in [False, True]:
        settings = AnswerSettings(answer_bilingual_preview=enabled)
        planner = planning.SearchPlanner(db.registry, settings=settings)
        statements.clear()
        for ids in (None, ["z", "a", "z"]):
            request = SearchRequest(
                query=EN, source_ids=ids, kinds=["note", "file", "note"], include_derived=False
            )
            for _ in range(2):
                assert not await planner.needs_translation(db.slug, request)
        if enabled:
            assert list(planner._languages) == [(db.slug, ("file", "note"), False, False)]
            assert len(statements) == 3 and statements[1] == statements[2]
            for version in (3, 2, 1):
                assert all(f"planning_mixed_prose_v{version}" in sql for sql in statements)
        else:
            assert list(planner._languages) == [
                (db.slug, None, ("file", "note"), False, False),
                (db.slug, ("a", "z"), ("file", "note"), False, False),
            ]
            assert statements == [MAIN_SQL + KIND_FILTER, MAIN_SQL + SOURCE_FILTER + KIND_FILTER]


@pytest.mark.parametrize("enabled", [False, True])
async def test_mixed_source_ingest_and_vote(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    body = (
        "Here is a long English description of the checklist and its regular maintenance. " * 5
        + "\n\n救援藥箱存放在北碼頭第三座藍色櫃內。"
    )
    keys = {"encoding", "extraction", "han_ratio", "last_checked_sha256", "title_origin"}
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="note", title="Mixed", media_type="text/markdown"),
            body.encode(),
        )
        sid = created["source"]["id"]
    with monkeypatch.context() as patch:
        if enabled:
            patch.setenv(PREVIEW, "true")
        else:
            patch.setattr(
                planning_language, "language_signals", lambda _: pytest.fail("Preview ran")
            )
        await run_worker(db.registry)
    async with db.connection() as conn:
        stored = await sources.get(conn, sid)
        assert stored is not None and stored.status == "ready"
        assert stored.metadata["han_ratio"] == 0.05
        if enabled:
            assert stored.metadata.keys() == keys | {"planning_mixed_prose_v3"}
            assert stored.metadata["planning_mixed_prose_v3"] is True
        else:
            assert stored.metadata.keys() == keys
    scope = SearchRequest(query="Where is the kit?", source_ids=[sid])
    assert not await planning.SearchPlanner(db.registry).needs_translation(db.slug, scope)
    preview = planning.SearchPlanner(
        db.registry, settings=AnswerSettings(answer_bilingual_preview=True)
    )
    assert await preview.needs_translation(db.slug, scope) is enabled


def test_refresh_language_requires_preview() -> None:
    runner = CliRunner()
    result = runner.invoke(source.app, ["refresh-language", "absent", "unused"])
    assert result.exit_code == 1
    assert result.output.strip() == f"Preview: set {PREVIEW}=true to refresh language metadata."
    help_result = runner.invoke(source.app, ["refresh-language", "--help"])
    assert help_result.exit_code == 0
    assert "Preview:" in help_result.output


async def test_refresh_after_edit_with_preview_disabled(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ingest import language_refresh

    monkeypatch.setenv(PREVIEW, "true")
    english = "The maintenance team regularly checks supplies and records results. " * 6
    mixed = english + "\n\n救援藥箱存放在北碼頭第三座藍色櫃內。"
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="note", title="Supplies", media_type="text/markdown"),
            mixed.encode(),
        )
        sid = created["source"]["id"]
    await run_worker(db.registry)
    request = SearchRequest(query="Where is the kit?", source_ids=[sid])
    assert await planning.SearchPlanner(db.registry).needs_translation(db.slug, request)

    monkeypatch.delenv(PREVIEW)
    async with db.connection() as conn, transaction(conn):
        await service.edit(conn, sid, english, None, "user:test")
    await run_worker(db.registry)
    assert not await planning.SearchPlanner(db.registry).needs_translation(db.slug, request)

    monkeypatch.setenv(PREVIEW, "true")
    result = await language_refresh.refresh(db.registry, db.slug, sid)
    assert result == {"source_id": sid, "version": 2, "status": "updated", "mixed_prose": False}
    assert not await planning.SearchPlanner(db.registry).needs_translation(db.slug, request)
    async with db.connection() as conn:
        before = await sources.get(conn, sid)
        assert before and before.metadata["planning_mixed_prose_v3"] is False
    retry = await language_refresh.refresh(db.registry, db.slug, sid)
    assert retry["status"] == "already_current"
    async with db.connection() as conn:
        assert await sources.get(conn, sid) == before
