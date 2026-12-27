"""Turn model answers into ordinary Markdown with portable citation links."""

import re

from glm.answer.citations import find_markers, skip_ranges
from glm.answer.types import Message
from glm.notes.links import label, passage_url
from glm.pages.service import PAGE_PROSE_FENCES

DERIVED_MARKER = "<!-- glm:derived -->"
_PAGE_ALIAS_RE = re.compile(
    r"(?P<leading>[ \t]+)\[\[(?P<after_space>[^\]\n]{1,80})\]\]"
    r"|\[\[(?P<before_space>[^\]\n]{1,80})\]\](?P<trailing>[ \t]*)"
)


def from_answer(message: Message, slug: str) -> str:
    targets = {
        c.marker: passage_url(slug, c.source_id, c.version, c.char_start, c.char_end)
        for c in message.citations
    }
    aliases: dict[str, tuple[int, str]] = {}
    if message.page and isinstance(message.page.get("aliases"), dict):
        for name, info in message.page["aliases"].items():
            if not isinstance(info, dict):
                continue
            marker = info.get("marker")
            if isinstance(marker, int) and marker in targets:
                aliases[name] = (marker, targets[marker])
            elif all(
                info.get(k) is not None for k in ("source_id", "version", "char_start", "char_end")
            ):
                label_num = marker if isinstance(marker, int) else 1
                url = passage_url(
                    slug,
                    str(info["source_id"]),
                    int(info["version"]),
                    int(info["char_start"]),
                    int(info["char_end"]),
                )
                aliases[name] = (label_num, url)
    for c in message.citations:
        aliases.setdefault(f"P{c.marker}", (c.marker, targets[c.marker]))

    def remove_alias(match: re.Match[str], space: str) -> str:
        before = message.content[match.start() - 1 : match.start()] if match.start() else ""
        after = message.content[match.end() : match.end() + 1]
        # Delete redundant whitespace, but never concatenate two neighboring words.
        return space if before.isalnum() and after.isalnum() else ""

    if message.format == "page":
        skip = skip_ranges(message.content, prose_fences=PAGE_PROSE_FENCES)

        def _is_skipped(start: int, end: int) -> bool:
            return any(s_start < end and start < s_end for s_start, s_end in skip)

        def replace_alias(match: re.Match[str]) -> str:
            if match["after_space"] is not None:
                b_start = match.end("leading")
                if _is_skipped(b_start, match.end()):
                    return match[0]
                alias = match["after_space"]
                if alias in aliases:
                    marker, url = aliases[alias]
                    return f"{match['leading']}[{marker}]({url})"
                return remove_alias(match, match["leading"])
            b_end = match.start("trailing")
            if _is_skipped(match.start(), b_end):
                return match[0]
            alias = match["before_space"]
            if alias in aliases:
                marker, url = aliases[alias]
                return f"[{marker}]({url}){match['trailing']}"
            return remove_alias(match, match["trailing"])

        body = _PAGE_ALIAS_RE.sub(replace_alias, message.content)
    else:
        spans = find_markers(message.content, valid=targets.keys())
        parts: list[str] = []
        cursor = 0
        for span in spans:
            parts.append(message.content[cursor : span.start])
            parts.append(f"[{span.marker}]({targets[span.marker]})")
            cursor = span.end
        parts.append(message.content[cursor:])
        body = "".join(parts)

    quotes = []
    for citation in message.citations:
        quoted = "\n".join("> " + line for line in citation.quote.split("\n"))
        title = label(citation.source_title or citation.source_id)
        quotes.append(f"{quoted}\n>\n> — [{title}]({targets[citation.marker]})")
    return (
        f"{DERIVED_MARKER}\n\n*Written by a model / 模型撰寫*\n\n{body}"
        + ("\n\n## Citations / 引用\n\n" + "\n\n".join(quotes) if quotes else "")
        + "\n"
    )
