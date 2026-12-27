"""Stored Chat budget behavior with Oracle persistence and a recording writer."""

from pathlib import Path

import pytest
from answer_data import PASSAGES, seed
from archive_support import fake_profiles
from conftest import Sandbox
from test_answers import thread

from glm.answer.kinds import CitedMarkdown, Retry
from glm.answer.service import Answers, Prepared
from glm.answer.types import Message, MessageRequest
from glm.api.sse import Event
from glm.db.sql import transaction
from glm.dto import ChunkInput, SourceCreate
from glm.embed import FakeEmbedder
from glm.llm.base import Turn
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import chat, chunks, sources


async def test_oracle_stored_chat_budget(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "models.toml"
    config.write_text(
        """
[profiles.fit]
provider="fake"
model="recording-fit"
max_input_tokens=8192
max_output_tokens=512
[profiles.limited]
provider="fake"
model="recording-limited"
max_input_tokens=1024
[profiles.source_limited]
provider="fake"
model="source-limited"
max_input_tokens=2048
[profiles.fast]
provider="fake"
model="fixture-fast"
[defaults]
chat="fit"
fast="fast"
""",
        encoding="utf-8",
    )
    profiles = Profiles(ModelSettings(models_file=config))
    writer = FakeModel()
    fast = FakeModel()
    monkeypatch.setattr(
        profiles, "build", lambda profile: fast if profile.model == "fixture-fast" else writer
    )
    answers = Answers(db.registry, profiles)
    text = "Aster cabinet: marker 🌿𠮷 is on the middle shelf. " + "Checklist notes. " * 550
    inputs = [ChunkInput(text_content=text, char_start=0, char_end=len(text))]
    embeddings = await FakeEmbedder().embed_documents([text])
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="note", title="Aster cabinet", metadata={"han_ratio": 0.0})
        )
        await sources.add_version(conn, source.id, text, inputs, embeddings=embeddings)

    async def exchange(profile: str) -> tuple[Prepared, list[Event]]:
        tid = await thread(db)
        prepared = await answers.prepare(
            db.slug,
            tid,
            MessageRequest(
                content="Where is the Aster cabinet marker?",
                source_ids=[source.id],
                model=profile,
            ),
        )
        events = [event async for event in answers.events(prepared)]
        return prepared, events

    for name in ("limited", "source_limited"):
        blocked, events = await exchange(name)
        error = next(event.data for event in events if event.name == "error")
        assert error["code"] == "model_input_too_large"
        assert not writer.calls
        assert not [e for e in events if e.name in {"delta", "message.completed"}]
        async with db.connection() as conn:
            saved = await chat.get_message(conn, error["message"]["id"])
            assert saved.thread_id == blocked.thread_id and saved.status == "failed"
            assert saved.error and saved.error["code"] == "model_input_too_large"
            assert not saved.citations and not saved.content
            trace = await chat.get_trace(conn, saved.id)
            assert "citation_quote_attribution" not in trace
            assert trace["mode"] == "full" and trace["passage_ids"]

    fitted, events = await exchange("fit")
    completed = next(event.data["message"] for event in events if event.name == "message.completed")
    assert any(event.name == "delta" for event in events)
    assert len(writer.calls) == 1
    async with db.connection() as conn:
        saved = await chat.get_message(conn, completed["id"])
        assert saved.thread_id == fitted.thread_id and saved.status == "completed"
        citation = saved.citations[0]
        assert citation.source_id == source.id and citation.version == 1
        assert (
            await chunks.read_range(conn, source.id, 1, citation.char_start, citation.char_end)
            == citation.quote
        )
        assert "marker 🌿𠮷 is on the middle shelf." in citation.quote


@pytest.mark.parametrize("expand", ["turns", "system"])
async def test_over_budget_retry_discards_draft(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expand: str
) -> None:
    class ExpandingMarkdown(CitedMarkdown):
        async def after(self, message: Message, attempt: int) -> Retry | None:
            if attempt != 1:
                return None
            assert "[1]" in message.content
            extra = "expanded retry context " * 800
            return Retry(
                turns=[
                    Turn(role="user", content=self.payload([]) if expand == "system" else extra)
                ],
                system=extra if expand == "system" else None,
            )

    await seed(db.registry, db.slug, PASSAGES[1:2])
    profiles = fake_profiles(tmp_path)
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare_exchange(
        db.slug,
        await thread(db),
        MessageRequest(content="Photovoltaic panels"),
        kind=ExpandingMarkdown,
        auto_title=False,
    )
    prepared.profile = prepared.profile.model_copy(update={"max_input_tokens": 1500})
    writer = FakeModel()
    monkeypatch.setattr(
        profiles, "build", lambda profile: writer if profile is prepared.profile else FakeModel()
    )
    events = [event async for event in answers.events(prepared)]
    assert any(e.name == "delta" for e in events)
    assert len(writer.calls) == 1
    error = next(e.data for e in events if e.name == "error")
    assert error["code"] == "model_input_too_large"
    assert not error["message"]["content"] and not error["message"]["citations"]
    async with db.connection() as conn:
        saved = await chat.get_message(conn, error["message"]["id"])
        assert saved.status == "failed" and saved.error and saved.error["code"] == error["code"]
        assert not saved.content and not saved.citations and saved.usage is None
        trace = await chat.get_trace(conn, saved.id)
        assert "citation_quote_attribution" not in trace
        assert not trace["warnings"]
