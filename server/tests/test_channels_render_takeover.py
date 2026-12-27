"""Generated rendering invariants, including literal code reconstruction."""

import random
import re

import pytest

from glm.answer.types import Citation, Message
from glm.channels import render
from glm.channels.adapters.discord import Discord
from glm.channels.types import Capabilities
from glm.dto import now


@pytest.mark.parametrize("marker", [1, 12])
def test_discord_embeds_only_formatter_references(marker: int) -> None:
    content = f"First paragraph.\n\n[{marker}] This is part of the answer.\n\nLast paragraph."
    message = Message(
        id="message",
        thread_id="thread",
        role="assistant",
        status="completed",
        content=content,
        created_at=now(),
        citations=[
            Citation(
                marker=marker,
                chunk_id="chunk",
                source_id="source",
                source_title="Field notes",
                source_kind="note",
                version=1,
                char_start=0,
                char_end=5,
                quote="Notes",
                provenance="original",
                page_from=None,
                page_to=None,
                heading_path=None,
            )
        ],
        suggestions=["Next question?"],
    )
    formatted = render.answer(message, "test", "en", None)
    [part] = render.split(formatted, Discord.capabilities)
    for text in (formatted, part):
        body = Discord.body(text)
        assert body["content"].startswith(content)
        assert "Next question?" in body["content"]
        assert body["embeds"] == [{"description": f"[{marker}] Field notes"}]
    assert formatted == f"{content}\n\n[{marker}] Field notes\n\n1. Next question?"
    assert render.split(formatted, Capabilities(4096, markup="html")) == [formatted]
    assert render.split(formatted, Capabilities(5000)) == [render.plain(formatted)]

    message.content = "Intro. " * 400 + "\n\n" + content
    parts = render.split(render.answer(message, "test", "en", None), Discord.capabilities)
    assert len(parts) > 1
    bodies = [Discord.body(part) for part in parts]
    assert all("embeds" not in item for item in bodies[:-1])
    assert content in bodies[-1]["content"]
    assert bodies[-1]["embeds"] == [{"description": f"[{marker}] Field notes"}]


def test_discord_never_infers_references_from_plain_paragraphs() -> None:
    text = "First.\n\n[1] Answer only.\n\n[12] Still the answer."
    body = Discord.body(text)
    assert "embeds" not in body
    assert body["content"] == text

    message = Message(
        id="message",
        thread_id="thread",
        role="assistant",
        status="completed",
        content=text,
        created_at=now(),
    )
    [part] = render.split(render.answer(message, "test", "en", None), Discord.capabilities)
    assert "embeds" not in Discord.body(part)


@pytest.mark.parametrize("markup", ["html", "discord", "plain"])
def test_generated_split_preserves_code_and_terminates(markup: str) -> None:
    rng = random.Random(20261111)
    for trial in range(60):
        code = "".join(
            rng.choice(["a", " ", "\n", "😀", "𠮷", "**", "__", "`" * 20]) for _ in range(60)
        )
        # A fence longer than every code backtick run; arbitrary long info is metadata.
        fence = "`" * (max(map(len, re.findall(r"`+", code)), default=0) + 3)
        md = f"# 第{trial}段\n\n- item\n\n{fence}{'python' * trial}\n{code}\n{fence}\n\n尾巴" * 2
        caps = Capabilities(180, markup=markup)  # type: ignore[arg-type]
        normalized = render.normalize_markdown(md)
        parts = render.split(normalized, caps)
        assert 0 < len(parts) < len(normalized) + 1
        for part in parts:
            rendered = (
                render.telegram(part)[0]
                if markup == "html"
                else render.discord(part)
                if markup == "discord"
                else part
            )
            assert render.units(rendered) <= caps.max_length
        if markup == "plain":
            assert "".join(parts) == render.plain(normalized), (
                "plain splitting lost stored whitespace"
            )
        else:
            reconstructed = []
            for part in parts:
                for token in render._MD.parse(part):
                    if token.type == "fence":
                        assert token.map is not None
                        assert (
                            part.rstrip().endswith(token.markup)
                            or token.markup in part.splitlines()[token.map[1] - 1]
                        )
                        reconstructed.append(token.content.removesuffix("\n"))
            expected = [
                t.content.removesuffix("\n")
                for t in render._MD.parse(normalized)
                if t.type == "fence"
            ]
            assert "".join(reconstructed) == "".join(expected), (
                "code characters changed at split boundaries"
            )


@pytest.mark.parametrize(
    "markdown,expected",
    [
        ("😀𠮷這是**重點**的內容，還有*斜體*字。", "😀𠮷這是重點的內容，還有斜體字。"),
        ("**結論：**這個方案可行。", "結論：這個方案可行。"),
        (
            "這是**「重點」**的內容，以及**（補充）**說明。",
            "這是「重點」的內容，以及（補充）說明。",
        ),
        ("價格為**NT$1,200**（含稅）", "價格為NT$1,200（含稅）"),
        ("- **項目一：**說明文字", "- 項目一：說明文字"),
        ("計算 2**10 = 1024 與 3**5 = 243。", "計算 2**10 = 1024 與 3**5 = 243。"),
        ("3*4等於12，5*6等於30", "3*4等於12，5*6等於30"),
        ("Use __init__.py plus __main__.", "Use __init__.py plus __main__."),
        ("a*b*c and x * y * z", "a*b*c and x * y * z"),
        ("https://example.test/__a*b__", "https://example.test/__a*b__"),
        ("未完成**", "未完成**"),
    ],
)
def test_complete_emphasis_matrix_utf16(markdown: str, expected: str) -> None:
    assert render.plain(markdown) == expected
    text, entities = render.telegram(markdown)
    assert text == expected
    for entity in entities:
        start, length = entity["offset"], entity["length"]
        span = text.encode("utf-16-le")[start * 2 : (start + length) * 2].decode("utf-16-le")
        assert span and "😀" not in span and "𠮷" not in span
    if "**重點**" in markdown:
        assert next(e for e in entities if e["type"] == "bold")["offset"] == 6
    assert render.plain(render.normalize_markdown(markdown)) == expected
    assert render.split(markdown, Capabilities(5000)) == [expected]
