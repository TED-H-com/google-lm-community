"""Wire contracts used by the browser, independent of provider wording."""

from typing import Any

import pytest

from glm.answer.citations import validate
from glm.answer.kinds import CitedMarkdown
from glm.answer.types import AnswerWarning, Message
from glm.dto import now


def assistant() -> Message:
    return Message(id="m", thread_id="t", role="assistant", status="streaming", created_at=now())


def test_warning_has_one_sentence_field_and_preserves_legacy_strings():
    message = assistant()
    message.add_warning("invalid_citation", "Left invalid citation [17] as text", marker=17)
    wire = message.model_dump(mode="json")
    assert wire["warnings"] == ["Left invalid citation [17] as text"]
    assert wire["warning_details"] == [
        {"code": "invalid_citation", "detail": "Left invalid citation [17] as text", "marker": 17}
    ]
    # Read snapshots written before the field was normalized, without re-emitting aliases.
    old = AnswerWarning.model_validate(
        {"code": "output_truncated", "text": "Old warning", "message": "Old warning"}
    )
    assert old.model_dump() == {"code": "output_truncated", "detail": "Old warning", "marker": None}
    message.warning_details.append(old)
    assert message.model_dump()["warning_details"][-1] == {
        "code": "output_truncated",
        "detail": "Old warning",
    }


@pytest.mark.parametrize("chinese", [False, True])
def test_gap_is_identified_only_when_the_server_supplied_it(chinese):
    message = assistant()
    message.content = "No evidence yet."
    validate(message, [], {"evidence": "none"}, chinese)
    assert message.model_dump()["gap_code"] == "insufficient_evidence"
    validate(message, [], {"evidence": "none", "gap": "2024 revenue is absent. 😀𠮷"}, chinese)
    assert message.gap == "2024 revenue is absent. 😀𠮷"
    assert "gap_code" not in message.model_dump()
    validate(message, [], {}, chinese, complete=False)
    assert message.gap is None and "gap_code" not in message.model_dump()


def test_repeated_partial_abandon_preserves_real_warnings_once():
    # Only the question/instructions are consumed by the composer constructor.
    from types import SimpleNamespace

    prepared: Any = SimpleNamespace(request=SimpleNamespace(content="question"), instructions=None)
    composer = CitedMarkdown(prepared)
    message = assistant()
    message.content = "Partial 😀𠮷 [17] trailing ["
    message.add_warning("output_truncated", "Limit reached")
    composer.abandon(message)
    first = message.model_dump()
    composer.abandon(message)
    assert message.model_dump() == first
    assert message.warnings == ["Limit reached", "Left invalid citation [17] as text"]
    assert message.evidence is None and message.gap is None and message.suggestions == []
    assert len(message.warning_details) == 2


async def test_warning_and_fallback_contract_survives_oracle_storage(db):
    from glm.answer.types import ModelRef
    from glm.db.sql import transaction
    from glm.store import chat

    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
        _, message = await chat.start_exchange(
            conn,
            thread.id,
            "question",
            ModelRef(profile="fake", provider="fake", model="deterministic"),
        )
        message.content = "No support [17]."
        validate(message, [], {}, False)
        message.status = "completed"
        await chat.finish(conn, message, {})
    async with db.connection() as conn:
        saved = (await chat.list_messages(conn, thread.id)).items[-1]
    assert saved.model_dump()["gap_code"] == "insufficient_evidence"
    assert saved.warnings == [
        "Left invalid citation [17] as text",
        "Model did not return valid answer metadata",
    ]
    assert saved.model_dump()["warning_details"] == [
        {"code": "invalid_citation", "detail": "Left invalid citation [17] as text", "marker": 17},
        {"code": "invalid_metadata", "detail": "Model did not return valid answer metadata"},
    ]
