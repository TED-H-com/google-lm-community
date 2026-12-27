"""Protocol projection; model calls use glm.llm, never the provider SDK."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any
from urllib.parse import urlsplit

from glm.answer.citations import UNFINISHED, _preserve_leading_code_indent
from glm.answer.service import Answers
from glm.answer.types import Message, MessageRequest
from glm.api.sse import Event
from glm.asyncio_tools import StreamPump
from glm.dto import new_id, now
from glm.llm.base import Delta, ModelError, Options, Turn
from glm.mcp import answer
from glm.mcp.auth import Access
from glm.mcp.settings import MCPSettings
from glm.notes.links import passage_url
from glm.openai_compat.models import CompletionRequest
from glm.store import notebook

logger = logging.getLogger(__name__)


def utility(body: CompletionRequest) -> bool:
    # Match explicit background-task instructions, not questions mentioning titles/tags.
    current = next(m.text() for m in reversed(body.messages) if m.role == "user")
    instructions = "\n".join(m.text() for m in body.messages if m.role in {"system", "developer"})
    head = (instructions[:2000] + "\n" + current[:2000]).lower()
    task = bool(
        re.search(
            r"\b(generate|create|write|suggest|return|provide)\b.{0,100}"
            r"\b(title|tags|keywords|follow-up questions)\b",
            head,
            re.S,
        )
    )
    context = any(
        s in head
        for s in (
            "conversation",
            "chat history",
            "chat_history",
            "### task",
            "following text",
            "following note",
        )
    )
    chinese = bool(re.search(r"(?:產生|生成|建立).{0,20}(?:標題|標籤|關鍵字)", head)) and any(
        s in head for s in ("對話", "以下文字", "以下筆記")
    )
    return task and context or chinese


def split_messages(body: CompletionRequest) -> tuple[str, list[Turn], str]:
    index = max(i for i, m in enumerate(body.messages) if m.role == "user")
    question = body.messages[index].text()
    history = [
        Turn(role="user" if m.role == "user" else "assistant", content=m.text())
        for m in body.messages[:index]
        if m.role in {"user", "assistant"}
    ]
    instructions = "\n\n".join(m.text() for m in body.messages if m.role in {"system", "developer"})
    if len(question) > 16000 or len(instructions) > 16000:
        raise ValueError("Question and system instructions must each be at most 16000 characters")
    return question, history, instructions


def public_message(message: Message, slug: str) -> dict[str, Any]:
    content = message.content
    chinese = Answers.chinese(content)
    if message.evidence not in {None, "grounded"}:
        label = (
            {"none": "無原始依據", "partial": "部分有依據"}.get(message.evidence or "", "")
            if chinese
            else message.evidence
        )
        content += f"\n\n{'證據' if chinese else 'Evidence'}: {label}."
        if message.gap:
            content += " " + message.gap
    if message.citations:
        content += "\n\n" + ("來源" if chinese else "Sources") + ":\n"
    url = MCPSettings().public_url
    for c in message.citations:
        title = re.sub(r"[\[\]\\\r\n]", " ", c.source_title or c.source_id)
        locator = f"v{c.version}, chars {c.char_start}–{c.char_end}"
        if c.heading_path:
            locator = c.heading_path.replace("\n", " ") + "; " + locator
        if c.page_from is not None:
            locator = f"p. {c.page_from}; " + locator
        if url:
            # The stable address: source + version + code-point range (never a passage id).
            path = urlsplit(passage_url(slug, c.source_id, c.version, c.char_start, c.char_end))
            target = f"{url.rstrip('/')}{path.path}?{path.query}"
            title = f"[{title}]({target})"
        label = "curated" if c.provenance == "derived" and c.approved else c.provenance
        content += f"[{c.marker}] {title} — {locator} ({label})\n"
    return {
        "role": "assistant",
        "content": content.rstrip(),
        "glm_citations": [c.model_dump(mode="json") for c in message.citations],
        "glm_evidence": message.evidence,
        **({"glm_support": message.support} if message.support is not None else {}),
        "glm_gap": message.gap,
        "glm_provenance": "derived",
    }


def usage(message: Message) -> dict[str, int | None]:
    prompt = message.usage.input_tokens if message.usage else None
    completion = message.usage.output_tokens if message.usage else None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion
        if prompt is not None and completion is not None
        else None,
    }


async def fast(answers: Answers, slug: str, body: CompletionRequest) -> Message:
    async with answers.registry.connection(slug) as conn:
        nb = await notebook.get(conn)
    name, profile = await answers.profiles.resolve(
        notebook_settings=nb.settings if nb else {}, slot="fast"
    )
    question, _, _ = split_messages(body)
    # JSON keeps all roles as data; no notebook retrieval, threads or audit writes.
    system = (
        "Title or classify the supplied conversation according to its utility task. "
        "Return only the requested title, tags, keywords or follow-ups. Use Taiwan "
        "Traditional Chinese for Chinese. Do not invent notebook facts."
    )
    turns = [
        Turn(
            role="user",
            content=json.dumps(
                {"question": question, "conversation": [m.model_dump() for m in body.messages]},
                ensure_ascii=False,
            ),
        )
    ]
    message = Message(
        id=new_id(),
        thread_id="",
        role="assistant",
        provenance="derived",
        status="completed",
        created_at=now(),
    )
    final_received = False
    model = answers.profiles.build(profile)
    async with answers.semaphore, asyncio.timeout(answers.profiles.settings.model_timeout):
        options = Options(max_output_tokens=512, effort=profile.effort)
        async with StreamPump(model.stream(system, turns, options)) as stream:
            async for event in stream:
                if isinstance(event, Delta):
                    message.content += event.text
                else:
                    final_received = True
                    message.usage = event.usage
    if not final_received:
        raise ModelError("model_incomplete", "The utility model stream ended before completion")
    return message


async def generate(
    answers: Answers,
    slug: str,
    body: CompletionRequest,
    access: Access,
    profile: str | None,
    thread_id: str | None,
) -> AsyncGenerator[Event | None, None]:
    """The answer service's events (None while nothing arrives); a utility task yields
    only `message.completed`."""
    if utility(body):
        message = await fast(answers, slug, body)
        yield Event("message.completed", {"message": message.model_dump(mode="json")})
        return
    question, history, instructions = split_messages(body)
    prepared = await answer.prepare(
        answers,
        slug,
        MessageRequest(content=question, model=profile),
        access,
        thread_id=thread_id,
        history=history,
        instructions=instructions,
        client="openai-compatible",
    )
    async with aclosing(answer.run(answers, prepared, idle=0.2)) as events:
        async for event in events:
            yield event


class CitationStream:
    """Send the model's text, holding only what the end can still take away.

    The whitespace before the first visible character is decided once, by the
    same leading rule as validation. Trailing whitespace and an unfinished
    ``[`` with digits at the end stay held. `rest` sends whatever the validated
    text still has after what was already sent.
    """

    def __init__(self) -> None:
        self.passages = 0
        self.raw = ""
        self.sent = ""
        self._lead: str | None = None
        self._visible = 0

    def _decide_lead(self) -> bool:
        if self._lead is not None:
            return True
        index = 0
        while index < len(self.raw) and self.raw[index].isspace():
            index += 1
        if index >= len(self.raw):
            return False
        self._visible = index
        self._lead = _preserve_leading_code_indent(self.raw[: index + 1])
        return True

    def _certain(self) -> str:
        if not self._decide_lead():
            return ""
        lead = self._lead
        assert lead is not None
        text = lead + self.raw[self._visible + 1 :]
        # `$` matches before one trailing newline, so `strip_unfinished` also
        # removes a `[digits` that has only that newline after it.
        match = UNFINISHED.search(text)
        if match:
            text = text[: match.start()]
        return text.rstrip()

    def feed(self, text: str) -> str:
        self.raw += text
        certain = self._certain()
        if not certain.startswith(self.sent):
            return ""
        fresh = certain[len(self.sent) :]
        self.sent = certain
        return fresh

    def rest(self, final: str) -> str:
        """What the finished content adds to the text already sent."""
        if final.startswith(self.sent):
            return final[len(self.sent) :]
        common = 0
        for a, b in zip(self.sent, final, strict=False):
            if a != b:
                break
            common += 1
        logger.warning("Streamed answer text diverged from the validated text at %d", common)
        return final[common:]
