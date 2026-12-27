"""Take-over regressions for format adapters; no database substitutes."""

import pytest

from glm.answer.citations import validate
from glm.answer.types import Message
from glm.dto import new_id, now
from glm.notes.from_answer import from_answer
from glm.notes.links import passage_url
from glm.pages.renderer import Renderer
from glm.pages.service import alias_map, judge_page_evidence, validate_page_draft
from glm.retrieve.types import Chunk, Hit, SourceRef


def message(content: str = "") -> Message:
    return Message(
        id=new_id(),
        thread_id=new_id(),
        role="assistant",
        status="completed",
        content=content,
        created_at=now(),
    )


@pytest.fixture
def passage() -> Hit:
    text = "無關😀𠮷。Trees 🌿𠮷 reduce heat."
    return Hit(
        chunk=Chunk(
            id=new_id(),
            source_id="source",
            version=1,
            ordinal=0,
            is_current=True,
            text=text,
            char_start=0,
            char_end=len(text),
        ),
        source=SourceRef(id="source", title=None, kind="note", provenance="original"),
        score=1,
        passage_text=text,
    )


def test_fallback_literals_cannot_become_citations_in_saved_notes(passage):
    literals = "臺灣😀𠮷 [1] [02] [2024] a[0] `[3]`\n```text\n[4]\n```\n| [5] | [99] |"
    draft = literals + "\nTrees 🌿𠮷 reduce heat. [[P1]]"
    msg = message()
    validate_page_draft(msg, draft, alias_map([passage]), [passage], {"evidence": "partial"}, False)
    assert msg.content.startswith(literals)
    (citation,) = msg.citations
    assert citation.marker not in {0, 1, 2, 3, 4, 5, 99, 2024}
    assert msg.content.endswith(f"[{citation.marker}]")
    assert passage.chunk.text[citation.char_start : citation.char_end] == citation.quote
    assert citation.quote == "Trees 🌿𠮷 reduce heat."
    note = from_answer(msg, "test")
    assert literals in note
    url = passage_url(
        "test", citation.source_id, citation.version, citation.char_start, citation.char_end
    )
    assert f"[{citation.marker}]({url})" in note


@pytest.mark.parametrize("complete", [True, False])
def test_fallback_preserves_arbitrary_bracket_bytes(complete):
    # Include the old shield itself, long/Unicode digits and partial brackets.
    draft = "臺灣😀𠮷 [\u200b1] [\u200b] [１２] [123456789012345] `[42]`\n["
    msg = message()
    validate_page_draft(msg, draft, {}, [], {"evidence": "none"}, True, complete=complete)
    assert msg.content == draft
    assert msg.citations == []


def test_ordinary_note_keeps_wikilinks_and_existing_markdown(passage):
    msg = message("Trees reduce heat [1].")
    validate(msg, [passage], {"evidence": "grounded"}, False)
    literal = "[[Wiki topic]] [[P1]] [[missing]] `[1]` [1](https://example.test)"
    msg.content += "\n" + literal
    note = from_answer(msg, "test")
    assert literal in note
    c = msg.citations[0]
    url = passage_url("test", c.source_id, c.version, c.char_start, c.char_end)
    assert f"Trees reduce heat [1]({url})." in note


async def test_page_evidence_uses_the_answer_rule_without_panel_requirements(passage):
    aliases = alias_map([passage])
    draft = "# Cooling\n## Evidence\nTrees reduce heat. [[P1]]\n## Next\nOK."
    rendered = await Renderer().render(draft, aliases)
    assert rendered["ok"]
    ordinary = message("Trees reduce heat. [1]\nOK.")
    validate(ordinary, [passage], {"evidence": "grounded"}, False)
    page = message()
    validate_page_draft(page, draft, aliases, [passage], {"evidence": "grounded"}, False)
    judge_page_evidence(page, rendered, aliases, {"evidence": "grounded"}, False)
    assert ordinary.evidence == "grounded"
    assert page.evidence == ordinary.evidence


@pytest.mark.parametrize("trailer", ["grounded", "strong"])
@pytest.mark.parametrize("cited", [False, True])
async def test_page_trailer_cannot_upgrade_uncited_claims(passage, trailer, cited):
    aliases = alias_map([passage])
    draft = "# Cooling\n## Evidence\nTrees reduce heat." + (" [[P1]]" if cited else "")
    draft += "\nConcrete absorbs afternoon radiation."
    rendered = await Renderer().render(draft, aliases)
    assert rendered["ok"]
    msg = message()
    metadata = {"evidence": trailer}
    validate_page_draft(msg, draft, aliases, [passage], metadata, False)
    judge_page_evidence(msg, rendered, aliases, metadata, False)
    assert msg.evidence == ("partial" if cited else "none")


@pytest.mark.parametrize(
    "draft,expected",
    [
        ("alpha[[missing]] beta", "alpha beta"),
        ("alpha [[missing]]beta", "alpha beta"),
        ("alpha [[missing]] beta", "alpha beta"),
        ("[[missing]] beta", "beta"),
        ("alpha [[missing]].", "alpha."),
        ("臺灣😀𠮷 [[missing]]", "臺灣😀𠮷"),
    ],
)
def test_unknown_page_alias_keeps_word_boundaries(draft, expected):
    msg = message(draft)
    msg.format, msg.page = "page", {"aliases": {}}
    assert from_answer(msg, "test").split("\n\n", 2)[2] == expected + "\n"


def test_marker_shield_has_linear_size_even_when_input_contains_sentinels():
    from glm.pages.service import _shield_plain

    draft = "\u200b" * 32 + "\U000f0000\U000f0001" + "[0]" * 100
    encoded, shield = _shield_plain(draft, {})
    assert len(encoded) <= 2 * len(draft)
    assert encoded.replace("[" + shield, "[") == draft
