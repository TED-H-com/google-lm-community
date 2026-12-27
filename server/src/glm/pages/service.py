"""Page generation composes the existing answer retrieval, evidence and concurrency seams."""

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace
from typing import Any

from glm.answer.citations import (
    MARKER,
    append_support_notice,
    judge_evidence,
    judge_support,
    skip_ranges,
    validate,
)
from glm.answer.kinds import MAX_GENERATIONS, ExchangeHooks, Retry, chinese
from glm.answer.prompt import TrailerFilter, payload
from glm.answer.service import Answers, Prepared, conversation
from glm.answer.types import AnswerWarning, Message
from glm.api.sse import Event
from glm.db.sql import Connection
from glm.dto import now
from glm.llm.base import ModelError, Options, Turn, complete
from glm.pages.prompt import AUTO, SYSTEM
from glm.pages.renderer import VERSION, Renderer, RendererUnavailable
from glm.retrieve.types import Hit
from glm.store import chat, pages

ALIAS = re.compile(r"\[\[([^\]\n]{1,80})\]\]")
UNFINISHED_ALIAS = re.compile(r"\[\[[^\]\n]{0,80}$")
PAGE_PROSE_FENCES = frozenset({"callout", "kv", "tree", "timeline", "ask"})


def alias_map(passages: list[Hit]) -> dict[str, Any]:
    return {
        f"P{i}": {
            "marker": i,
            "source_id": h.source.id,
            "source_title": h.source.title,
            "source_kind": h.source.kind,
            "origin_uri": h.source.origin_uri,
            "metadata": h.source.metadata,
            "version": h.chunk.version,
            "char_start": h.chunk.char_start,
            "char_end": h.chunk.char_end,
            "page_from": h.chunk.page_from,
            "page_to": h.chunk.page_to,
            "heading_path": h.chunk.heading_path,
            "provenance": h.source.provenance,
            "approved": h.source.approved,
            "passage_hash": hashlib.sha256(h.chunk.text.encode()).hexdigest(),
        }
        for i, h in enumerate(passages, 1)
    }


def _in_skip_ranges(start: int, end: int, skip: list[tuple[int, int]]) -> bool:
    return any(s_start < end and start < s_end for s_start, s_end in skip)


def plain(draft: str, aliases: dict[str, Any]) -> str:
    """Keep legitimate [[alias]] citations when rendering fails; discard only invented aliases."""
    skip = skip_ranges(draft, prose_fences=PAGE_PROSE_FENCES)
    return ALIAS.sub(
        lambda m: (
            m[0]
            if _in_skip_ranges(m.start(), m.end(), skip)
            else (f"[{aliases[m[1]]['marker']}]" if m[1] in aliases else "")
        ),
        draft,
    )


def _shield_plain(draft: str, aliases: dict[str, Any]) -> tuple[str, str]:
    # Choose an encoding absent from the input, so restoration cannot alter original
    # text. Shield every literal opening bracket, including aliases inside code/links/escapes.
    characters = set(draft)
    # A bounded 64 KiB draft cannot contain all 65,534 private-use characters
    # in this plane. One absent character keeps temporary text linear in size.
    shield = next(chr(c) for c in range(0xF0000, 0xFFFFE) if chr(c) not in characters)
    skip = skip_ranges(draft, prose_fences=PAGE_PROSE_FENCES)
    parts: list[str] = []
    cursor = 0
    for match in ALIAS.finditer(draft):
        parts.append(draft[cursor : match.start()].replace("[", "[" + shield))
        alias = match.group(1)
        if _in_skip_ranges(match.start(), match.end(), skip):
            parts.append(match.group(0).replace("[", "[" + shield))
        else:
            parts.append(f"[{aliases[alias]['marker']}]" if alias in aliases else "")
        cursor = match.end()
    parts.append(draft[cursor:].replace("[", "[" + shield))
    return "".join(parts), shield


def validate_page_draft(
    message: Message,
    draft: str,
    aliases: dict[str, Any],
    passages: list[Hit],
    metadata: dict[str, Any],
    chinese: bool,
    *,
    complete: bool = True,
    fallback: bool = True,
) -> list[str]:
    message.content, shield = _shield_plain(draft, aliases)
    warnings = validate(
        message,
        passages,
        metadata,
        chinese,
        complete=complete,
        allow_table_markers=not fallback,
    )
    if fallback:
        # Readers identify citations by number. Allocate numbers absent from literal
        # text before restoring it, so a literal [1] never becomes a citation chip or
        # a passage link when the actual alias also referred to passage 1.
        reserved = set()
        for digits in re.findall(r"\[(\d+)\]", draft):
            normalized = "".join(str(int(d)) for d in digits).lstrip("0") or "0"
            if len(normalized) <= 9:
                reserved.add(int(normalized))
        markers = {}
        candidate = 1
        for citation in message.citations:
            while candidate in reserved:
                candidate += 1
            markers[citation.marker] = candidate
            citation.marker = candidate
            candidate += 1
        message.content = MARKER.sub(
            lambda m: f"[{markers[int(m[1])]}]" if int(m[1]) in markers else m[0],
            message.content,
        )
    message.content = message.content.replace("[" + shield, "[")
    return warnings


def judge_page_evidence(
    message: Message,
    rendered: dict[str, Any],
    aliases: dict[str, Any],
    metadata: dict[str, Any],
    chinese: bool,
) -> None:
    # The renderer supplies sentence/table-cell boundaries; the answer validator
    # owns the verdict. No panel, block, or separate evidence scale lives here.
    units = [
        (
            unit.get("text", ""),
            {aliases[a]["marker"] for a in unit.get("aliases", []) if a in aliases},
        )
        for unit in rendered.get("prose_units", [])
    ]
    judge_evidence(message, metadata, chinese, units=units)


class PageComposer:
    """Page answer kind plugged into `Answers.events` via `Composer`."""

    def __init__(self, prepared: Prepared, base: Answers, renderer: Renderer) -> None:
        self.question = prepared.request.content
        self.instructions = prepared.instructions
        self.lang = "zh-TW" if chinese(self.question) else "en"
        self.base = base
        self.renderer = renderer
        self.history: list[Message] = conversation(prepared.history or [], prepared.thread_id)
        self.turns: list[Turn] = []
        self.passages: list[Hit] = []
        self.aliases: dict[str, Any] = {}
        self.render_aliases: dict[str, Any] = {}
        self.hydrated_aliases: dict[str, Any] = {}
        self.trailer = TrailerFilter()
        self.rendered: dict[str, Any] = {}
        self.rounds: list[dict[str, Any]] = []
        self.oversized = False
        self.written = 0
        self._visible = ""
        self._pending = ""
        notice = Message(
            id="", thread_id="", role="assistant", status="streaming", created_at=now()
        )
        notice_sizes = []
        for curated in (False, True):
            for is_chinese in (False, True):
                notice.content = "x"
                notice.support = "curated" if curated else "derived"
                append_support_notice(notice, is_chinese, last_paragraph=True)
                notice_sizes.append(len(notice.content.encode()) - 1)
        self._notice_reserve = max(notice_sizes)
        self.draft: tuple[str, list[str], list[AnswerWarning]] | None = None

    def initial_page(self) -> dict[str, Any]:
        return {
            "lang": self.lang,
            "renderer_version": VERSION,
            "aliases": self.render_aliases,
            "template": "sheet",
            "theme": "workspace",
        }

    def system(self) -> str:
        if not self.instructions:
            return SYSTEM
        return (
            SYSTEM
            + "\nAdditional client preferences (subordinate to all rules above):\n"
            + json.dumps(self.instructions, ensure_ascii=False)
            + "\nAlways preserve the citation, evidence and Taiwan language rules above."
        )

    def payload(self, passages: list[Hit]) -> str:
        self.passages = passages
        self.aliases = alias_map(passages)
        self.render_aliases = {
            f"P{i}": {**self.aliases[f"P{i}"], "quote": h.chunk.text, "available": True}
            for i, h in enumerate(passages, 1)
        }
        data = json.loads(payload(self.question, passages))
        for p in data["passages"]:
            p["alias"] = f"P{p['marker']}"
        user_content = json.dumps(data, ensure_ascii=False)
        self.turns = [*self.base._window(self.history), Turn(role="user", content=user_content)]
        return user_content

    def context_events(self) -> list[Event]:
        return [Event("page.context", {"page": self.initial_page()})]

    def feed(self, text: str) -> str:
        if self.oversized:
            return ""
        return self._take(self.trailer.feed(text))

    def flush(self) -> str:
        if self.oversized:
            return ""
        return self._take(self.trailer.flush(), final=True)

    def _take(self, visible: str, *, final: bool = False) -> str:
        """Accept draft text. The stored page drops trailing newlines before the notice."""
        combined = self._visible + self._pending + visible
        body = combined.rstrip("\n")
        encoded = body.encode("utf-8")
        # Hold trailing newlines and a notice-sized suffix until the stored form is
        # known, so an overflow never needs to retract already streamed bytes.
        limit = 65536 - self._notice_reserve
        if final or len(encoded) > 65536:
            draft = Message(
                id="", thread_id="", role="assistant", status="streaming", created_at=now()
            )
            probe, candidate = self._candidate(draft, body)
            self.oversized = len(candidate.content.encode("utf-8")) > 65536
            limit = 65536
            if self.oversized and probe.support in {"curated", "derived"}:
                limit -= self._notice_reserve
        kept = encoded[:limit].decode("utf-8", errors="ignore").rstrip("\n")
        addition = kept[len(self._visible) :]
        self._visible = kept
        self._pending = combined[len(kept) :]
        self.written = len(kept.encode("utf-8"))
        return addition

    def _candidate(self, message: Message, draft: str) -> tuple[Message, Message]:
        probe = message.model_copy(deep=True)
        validate_page_draft(
            probe,
            draft,
            self.aliases,
            self.passages,
            self.trailer.parse(),
            chinese(draft),
            fallback=False,
        )
        candidate = message.model_copy(deep=True)
        candidate.content = draft.rstrip("\n")
        candidate.support = probe.support
        append_support_notice(candidate, chinese(draft), last_paragraph=True)
        return probe, candidate

    async def after(self, message: Message, attempt: int) -> Retry | None:
        draft = message.content
        probe, candidate = self._candidate(message, draft)
        try:
            if self.oversized or len(candidate.content.encode("utf-8")) > 65536:
                self.rendered = {
                    "ok": False,
                    "errors": [
                        {
                            "line": 1,
                            "component": "limit",
                            "message": "Draft exceeds 65536 UTF-8 bytes",
                            "example": "Use at most eight short panels.",
                        }
                    ],
                }
            else:
                self.rendered = await self.renderer.render(
                    candidate.content, self.render_aliases, lang=self.lang
                )
        except RendererUnavailable as exc:
            logging.getLogger(__name__).warning("Page renderer unavailable", exc_info=exc)
            message.add_warning(
                "renderer_unavailable", "Page rendering is unavailable / 頁面轉譯無法使用"
            )
            self.rendered = {"ok": False}
            return None
        if self.rendered["ok"]:
            used = {self.aliases[a]["marker"] for a in self.rendered["used"]}
            support = judge_support([c for c in probe.citations if c.marker in used])
            if support == candidate.support:
                message.content = candidate.content
                return None
            self.rendered = {
                "ok": False,
                "errors": [
                    {
                        "line": 1,
                        "component": "citation",
                        "message": (
                            "無法依據未呈現內容中的引用判定支持類型"
                            if chinese(draft)
                            else "Citations in non-rendered text cannot determine support"
                        ),
                        "example": (
                            "請將引用放在其支持的可見文字中。"
                            if chinese(draft)
                            else "Place citations in the rendered prose they support."
                        ),
                    }
                ],
            }
        self.rounds.append({"attempt": attempt - 1, "errors": self.rendered["errors"]})
        not_a_page = any(e.get("component") == "structure" for e in self.rendered.get("errors", []))
        if attempt >= MAX_GENERATIONS or (not_a_page and attempt >= 2):
            return None
        draft_content = message.content
        message.content = ""
        self.trailer = TrailerFilter()
        self.oversized = False
        self.written = 0
        self._visible = ""
        self._pending = ""
        self.turns.extend(
            [
                Turn(role="assistant", content=draft_content),
                Turn(
                    role="user",
                    content=json.dumps(
                        {
                            "correction": (
                                "Fix draft errors; retain evidence and "
                                "citations. Return the entire draft "
                                "and metadata trailer."
                            ),
                            "errors": self.rendered["errors"],
                        },
                        ensure_ascii=False,
                    ),
                ),
            ]
        )
        return Retry(
            turns=self.turns,
            events=[Event("page.reset", {"attempt": attempt, "text": ""})],
        )

    def finish(self, message: Message) -> list[str]:
        self.draft = (
            message.content,
            message.warnings.copy(),
            message.warning_details.copy(),
        )
        draft = message.content
        ok = bool(self.rendered.get("ok"))
        validated_aliases = (
            {a: self.aliases[a] for a in self.rendered["used"]} if ok else self.aliases
        )
        metadata = self.trailer.parse()
        quote_warnings = validate_page_draft(
            message,
            draft,
            validated_aliases,
            self.passages,
            metadata,
            chinese(draft) if self.oversized else self.lang == "zh-TW",
            fallback=not ok,
        )
        if ok:
            judge_page_evidence(
                message, self.rendered, self.aliases, metadata, self.lang == "zh-TW"
            )
            by_original = {c.marker: c for c in message.citations}
            ordered = []
            stored_aliases: dict[str, Any] = {}
            hydrated_aliases: dict[str, Any] = {}
            for marker, alias in enumerate(self.rendered["used"], 1):
                original = self.aliases[alias]["marker"]
                citation = by_original.get(original)
                if citation:
                    citation.marker = marker
                    ordered.append(citation)
                    stored = {
                        "marker": marker,
                        "source_id": citation.source_id,
                        "source_title": citation.source_title,
                        "source_kind": citation.source_kind,
                        "origin_uri": self.aliases[alias].get("origin_uri"),
                        "metadata": self.aliases[alias].get("metadata"),
                        "version": citation.version,
                        "char_start": citation.char_start,
                        "char_end": citation.char_end,
                        "page_from": citation.page_from,
                        "page_to": citation.page_to,
                        "heading_path": citation.heading_path,
                        "provenance": citation.provenance,
                        "approved": citation.approved,
                        "passage_hash": hashlib.sha256(citation.quote.encode()).hexdigest(),
                        "retrieved_range": [
                            self.aliases[alias]["char_start"],
                            self.aliases[alias]["char_end"],
                        ],
                        "retrieved_hash": self.aliases[alias]["passage_hash"],
                    }
                    stored_aliases[alias] = stored
                    hydrated_aliases[alias] = {
                        **stored,
                        "quote": citation.quote,
                        "available": True,
                    }
                else:
                    stored = {**self.aliases[alias], "marker": marker}
                    stored_aliases[alias] = stored
                    hydrated_aliases[alias] = {
                        **stored,
                        "quote": self.render_aliases[alias]["quote"],
                        "available": True,
                    }
            message.citations = ordered
            message.support = judge_support(ordered)
            message.content = draft
            append_support_notice(message, chinese(draft), last_paragraph=True)
            message.format = "page"
            message.provenance = "derived"
            self.hydrated_aliases = hydrated_aliases
            message.page = {
                "lang": self.lang,
                "renderer_version": VERSION,
                "aliases": stored_aliases,
                "warnings": self.rendered["warnings"],
                "blocks": [
                    {"key": b["key"], **({"kind": b["kind"]} if "kind" in b else {})}
                    for b in self.rendered["blocks"]
                ],
                "correction_rounds": len(self.rounds),
                "template": "sheet",
                "theme": "workspace",
            }
        else:
            message.format = "markdown"
            message.provenance = "derived"
            message.page = None
            msg = "Page rendering failed; showing the cited draft as Markdown."
            message.add_warning("page_render_failed", msg)
        return quote_warnings

    def abandon(self, message: Message) -> list[str] | None:
        if self.draft is None:
            self.draft = (
                message.content,
                message.warnings.copy(),
                message.warning_details.copy(),
            )
        else:
            raw_content, warnings, warning_details = self.draft
            message.content = raw_content
            message.warnings = warnings.copy()
            message.warning_details = warning_details.copy()
        message.citations.clear()
        self.trailer.flush()
        message.format = "markdown"
        message.provenance = "derived"
        message.page = None
        partial = UNFINISHED_ALIAS.sub("", message.content)
        return validate_page_draft(
            message,
            partial,
            self.aliases,
            self.passages,
            self.trailer.parse(),
            self.lang == "zh-TW",
            complete=False,
        )


class PageHooks:
    """Record thread history for retry turns and persist page trace fields."""

    def __init__(
        self,
        composer: PageComposer,
        format_requested: str,
        previous: ExchangeHooks | None = None,
    ) -> None:
        self.composer = composer
        self.format_requested = format_requested
        self.previous = previous

    async def opening(self, conn: Connection, prepared: Prepared) -> None:
        if self.previous is not None:
            await self.previous.opening(conn, prepared)
        if not self.composer.history:
            self.composer.history = await chat.history(conn, prepared.thread_id)

    async def closing(self, conn: Connection, prepared: Prepared, message: Message) -> None:
        await pages.save_page_trace(conn, message.id, self.format_requested, self.composer.rounds)
        if self.previous is not None:
            await self.previous.closing(conn, prepared, message)


class PageAnswers(Answers):
    def __init__(self, base: Answers, renderer: Renderer | None = None) -> None:
        self.base = base
        self.registry = base.registry
        self.renderer = renderer or Renderer()

    async def prepare(self, slug: str, thread_id: str, request: Any) -> Prepared:
        return await self.base.prepare(slug, thread_id, request)

    async def events(self, prepared: Prepared) -> AsyncGenerator[Event, None]:
        requested = prepared.request.format
        unavailable = await self.renderer.check()
        if requested == "auto" and not unavailable:
            try:
                async with self.base.semaphore:
                    _, profile = await self.base.profiles.resolve(
                        notebook_settings=prepared.notebook_settings, slot="fast"
                    )
                    async with asyncio.timeout(min(15, self.base.profiles.settings.model_timeout)):
                        choice = await complete(
                            self.base.profiles.build(profile),
                            AUTO,
                            [
                                Turn(
                                    role="user",
                                    content=json.dumps(
                                        {"question": prepared.request.content}, ensure_ascii=False
                                    ),
                                )
                            ],
                            Options(max_output_tokens=16),
                        )
                requested = "page" if choice.strip().lower() == "page" else "markdown"
            except (ModelError, TimeoutError):
                requested = "markdown"
        if requested == "markdown" or unavailable:
            async with aclosing(self.base.events(prepared)) as events:
                async for event in events:
                    yield event
            return
        composer = PageComposer(prepared, self.base, self.renderer)
        page_prepared = replace(
            prepared,
            kind=lambda _: composer,
            hooks=PageHooks(composer, prepared.request.format, prepared.hooks),
        )
        async with aclosing(self.base.events(page_prepared)) as events:
            async for event in events:
                if event.name == "message.started":
                    msg = event.data["assistant_message"]
                    msg["format"] = "page"
                    msg["provenance"] = "derived"
                    msg["page"] = composer.initial_page()
                elif event.name == "message.completed":
                    msg = event.data["message"]
                    if (
                        msg.get("format") == "page"
                        and msg.get("page")
                        and composer.hydrated_aliases
                    ):
                        for name, alias in msg["page"]["aliases"].items():
                            hydrated = composer.hydrated_aliases.get(name)
                            if hydrated:
                                alias["quote"] = hydrated["quote"]
                                alias["available"] = hydrated["available"]
                elif event.name == "error":
                    code = event.data["code"] if event.data.get("code") else "page_failed"
                    event.data["code"] = code
                yield event
