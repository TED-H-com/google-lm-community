"""Deterministic safe exports. Model text is never interpreted as HTML."""

import csv
import html
import io
import json
import unicodedata
from typing import Any

from glm.notes.links import label, passage_url

_SECTION_TITLES: dict[str, dict[str, str]] = {
    "en": {
        "summary": "Summary",
        "findings": "Findings",
        "limitations": "Limitations",
        "concepts": "Key concepts",
        "glossary": "Glossary",
        "review": "Review questions",
        "questions": "Questions and answers",
        "custom": "Your transformation",
    },
    "zh-Hant": {
        "summary": "摘要",
        "findings": "主要發現",
        "limitations": "限制",
        "concepts": "核心概念",
        "glossary": "詞彙表",
        "review": "複習問題",
        "questions": "問與答",
        "custom": "自訂整理",
    },
}


def units(content: dict) -> list[dict]:
    return [u for section in content.get("sections", []) for u in section.get("units", [])]


def _host_name(artifact: dict[str, Any], speaker: int) -> str:
    hosts = (artifact.get("parameters") or {}).get("hosts") or []
    idx = (speaker - 1) if speaker in {1, 2} else 0
    if idx < len(hosts):
        h = hosts[idx]
        name = h.get("name") if isinstance(h, dict) else getattr(h, "name", None)
        if name:
            return str(name)
    return "Alex" if idx == 0 else "Jamie"


def markdown(artifact: dict[str, Any], slug: str | None = None) -> str:
    nb_slug = slug or artifact.get("notebook")
    targets = (
        {
            c["marker"]: passage_url(
                str(nb_slug),
                str(c["source_id"]),
                int(c["version"]),
                int(c["char_start"]),
                int(c["char_end"]),
            )
            for c in artifact.get("citations", [])
        }
        if nb_slug
        else {}
    )
    lang = "zh-Hant" if artifact.get("language") == "zh-Hant" else "en"
    lines = [
        f"# {artifact['title']}",
        "",
        "衍生內容 · 請核對原始來源。"
        if lang == "zh-Hant"
        else "Derived content · Check the original sources.",
        "",
    ]

    def fmt_ref(marker: int) -> str:
        url = targets.get(marker)
        return f"[{marker}]({url})" if url else f"[{marker}]"

    def fmt_unverified(unit: dict) -> str:
        if not unit.get("unverified"):
            return ""
        reason = str(unit.get("unverified_reason") or "").strip()
        if lang == "zh-Hant":
            return f" [未驗證：{reason}]" if reason else " [未驗證]"
        return f" [Unverified: {reason}]" if reason else " [Unverified]"

    def emit(unit: dict, depth: int = 0) -> None:
        labels = [str(unit[k]) for k in ("date", "subject", "dimension", "question") if unit.get(k)]
        if labels:
            lines.append("  " * depth + "- " + " · ".join(labels))
        if unit.get("choices"):
            correct_idx = unit.get("correct")
            correct_tag = "✓ 正確答案" if lang == "zh-Hant" else "✓ Correct"
            for idx, choice in enumerate(unit["choices"]):
                is_correct = idx == correct_idx
                mark = "[x]" if is_correct else "[ ]"
                suffix = f" ({correct_tag})" if is_correct else ""
                lines.append("  " * (depth + 1) + f"- {mark} {choice}{suffix}")
        speaker_prefix = (
            f"**{_host_name(artifact, int(unit['speaker']))}**: "
            if unit.get("speaker") in {1, 2}
            else ""
        )
        refs_part = " ".join(fmt_ref(int(r)) for r in unit.get("refs", []))
        ref_suffix = f" {refs_part}" if refs_part else ""
        lines.append(
            "  " * depth + "- " + speaker_prefix + unit["text"] + ref_suffix + fmt_unverified(unit)
        )
        for child in unit.get("children", []):
            emit(child, depth + 1)

    sections = (artifact.get("content") or {}).get("sections", [])
    if artifact["kind"] == "extraction":

        def cell_text(value: str) -> str:
            return " ".join(value.splitlines()).replace("\\", "\\\\").replace("|", "\\|")

        fields = artifact["parameters"].get("fields", [])
        source = "來源" if lang == "zh-Hant" else "Source"
        lines.append("| " + " | ".join(cell_text(v) for v in [source, *fields]) + " |")
        lines.append("| " + " | ".join("---" for _ in range(len(fields) + 1)) + " |")
        missing = "未取得可核對的值" if lang == "zh-Hant" else "No verified value"
        for row in artifact["content"].get("table") or []:
            values = [cell_text(row["source_title"])]
            for cell in row["cells"]:
                value = cell_text(cell["value"] if cell["value"] is not None else missing)
                if cell["field"] in row.get("incomplete_fields", []):
                    value += "（抽取未完成）" if lang == "zh-Hant" else " (incomplete)"
                values.append(value + " " + " ".join(fmt_ref(r) for r in cell["refs"]))
            lines.append("| " + " | ".join(values) + " |")
        sections = []
    titles_map = _SECTION_TITLES.get(lang, _SECTION_TITLES["en"])
    for section in sections:
        sec_id = str(section.get("id") or "")
        sec_title = section.get("title") or titles_map.get(sec_id)
        if sec_title:
            lines.extend([f"## {sec_title}", ""])
        for unit in section.get("units", []):
            emit(unit)
        if sec_title:
            lines.append("")
    for c in artifact.get("citations", []):
        raw_title = str(c["source_title"] or c["source_id"])
        target_url = targets.get(c["marker"])
        source_display = f"[{label(raw_title)}]({target_url})" if target_url else raw_title
        lines += [
            "",
            f"[{c['marker']}] {source_display} "
            f"(v{c['version']}, {c['char_start']}:{c['char_end']})",
            f"> {c['quote']}",
        ]
    return "\n".join(lines) + "\n"


def _truncate_at_boundary(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"[:limit]
    window = text[: limit - 1]
    space_idx = window.rfind(" ")
    if space_idx >= max(4, len(window) - 24):
        window = window[:space_idx].rstrip(" ,;:-—")
    else:
        window = window.rstrip()
    return f"{window}…"


def notification_body(
    artifact: dict[str, Any],
    *,
    kind_label: str,
    source_count: int,
    feed: str | None = None,
) -> str:
    lang = "zh-Hant" if artifact.get("language") == "zh-Hant" else "en"
    if lang == "zh-Hant":
        header = f"**{kind_label}** · 來自 {source_count} 份來源"
    else:
        src_word = "source" if source_count == 1 else "sources"
        header = f"**{kind_label}** · From {source_count} {src_word}"
    content = artifact.get("content") or {}
    summary_lines: list[str] = []
    for u in units(content)[:2]:
        text = " ".join(str(u.get("text") or "").split())
        if not text:
            continue
        if u.get("question"):
            q = " ".join(str(u["question"]).split())
            head = f"- {q} — {text}"
        elif u.get("date"):
            d = " ".join(str(u["date"]).split())
            head = f"- {d}: {text}"
        elif u.get("subject") and u.get("dimension"):
            s = " ".join(str(u["subject"]).split())
            dim = " ".join(str(u["dimension"]).split())
            head = f"- {s} ({dim}): {text}"
        else:
            head = f"- {text}"
        suffix = ""
        refs_str = _truncate_at_boundary(" ".join(f"[{r}]" for r in u.get("refs", [])), 60)
        if refs_str:
            suffix = f" {refs_str}"
        if u.get("unverified"):
            reason = _truncate_at_boundary(str(u.get("unverified_reason") or "").strip(), 40)
            tag = (
                (f"[未驗證：{reason}]" if reason else "[未驗證]")
                if lang == "zh-Hant"
                else (f"[Unverified: {reason}]" if reason else "[Unverified]")
            )
            suffix = f"{suffix} {tag}"
        max_head = max(10, 200 - len(suffix))
        head = _truncate_at_boundary(head, max_head)
        line = _truncate_at_boundary(f"{head}{suffix}", 200)
        summary_lines.append(line)
    parts = [header]
    if summary_lines:
        parts.append("\n".join(summary_lines))
    if feed:
        parts.append(f"Podcast RSS 訂閱：{feed}" if lang == "zh-Hant" else f"Podcast feed: {feed}")
    return "\n\n".join(parts)


def export(artifact: dict, format: str, slug: str | None = None) -> tuple[bytes, str, str]:
    text = markdown(artifact, slug=slug)
    notebook_slug = slug or artifact.get("notebook")
    targets = {
        c["marker"]: passage_url(
            str(notebook_slug), c["source_id"], c["version"], c["char_start"], c["char_end"]
        )
        for c in artifact.get("citations", [])
        if notebook_slug
    }
    if format == "markdown":
        return text.encode(), "text/markdown; charset=utf-8", "md"
    if artifact["kind"] == "extraction" and format == "json":
        result = {
            "provenance": "derived",
            "fields": artifact["parameters"].get("fields", []),
            "rows": artifact["content"].get("table") or [],
            "citations": artifact.get("citations", []),
        }
        return json.dumps(result, ensure_ascii=False).encode(), "application/json", "json"
    if artifact["kind"] == "extraction" and format == "csv":
        out = io.StringIO(newline="")
        writer = csv.writer(out, quoting=csv.QUOTE_ALL)

        def safe_cell(value: str) -> str:
            # Importers can treat tabs as delimiters or ignore invisible prefixes.
            controls = {"Cc", "Cf", "Zl", "Zp"}
            flat = "".join(" " if unicodedata.category(c) in controls else c for c in value)
            if (value and unicodedata.category(value[0]) in controls) or unicodedata.normalize(
                "NFKC", flat
            ).lstrip().startswith(("=", "+", "-", "@", "|")):
                return "'" + flat
            return flat

        fields = artifact["parameters"].get("fields", [])
        header = ["Source", "Source ID", "Provenance"]
        for field in fields:
            header.extend([field, field + " citations"])
        header.append("Incomplete fields")
        writer.writerow([safe_cell(value) for value in header])
        for row in artifact["content"].get("table") or []:
            values = [row["source_title"], row["source_id"], "derived"]
            for cell in row["cells"]:
                values.extend(
                    [
                        cell["value"] or "",
                        " ".join(
                            f"[{r}]({targets[r]})" if r in targets else f"[{r}]"
                            for r in cell["refs"]
                        ),
                    ]
                )
            values.append(", ".join(row.get("incomplete_fields", [])))
            writer.writerow([safe_cell(value) for value in values])
        return out.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "csv"
    if format == "html":
        # <pre> keeps the standalone export readable without JS or untrusted markup.
        escaped = html.escape(text)
        # Only server-built citation addresses become HTML. Model-authored links,
        # markup and source titles stay escaped text.
        for marker, target in targets.items():
            escaped = escaped.replace(
                html.escape(f"[{marker}]({target})"),
                f'<a href="{html.escape(target, quote=True)}">[{marker}]</a>',
            )
        page = (
            f'<!doctype html><html lang="{artifact["language"]}"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width">'
            f"<title>{html.escape(artifact['title'])}</title><body>"
            '<pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
            f"{escaped}</pre></body></html>"
        )
        return page.encode(), "text/html; charset=utf-8", "html"
    if format == "csv" and artifact["kind"] in {"flashcards", "quiz"}:
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(
            ["Front", "Back", "Citations", "Provenance", "Choices", "Correct", "Verification"]
        )
        lang = "zh-Hant" if artifact.get("language") == "zh-Hant" else "en"

        def safe(value: str) -> str:
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

        for u in units(artifact["content"]):
            unv = bool(u.get("unverified"))
            reason = str(u.get("unverified_reason") or "").strip()
            back_val = str(u.get("text") or "")
            if unv:
                prefix = (
                    (f"[未驗證：{reason}] " if reason else "[未驗證] ")
                    if lang == "zh-Hant"
                    else (f"[Unverified: {reason}] " if reason else "[Unverified] ")
                )
                back_val = f"{prefix}{back_val}"
            choices_list = u.get("choices") or []
            choices_str = " | ".join(str(c) for c in choices_list)
            correct_idx = u.get("correct")
            correct_str = (
                str(choices_list[correct_idx])
                if isinstance(correct_idx, int) and 0 <= correct_idx < len(choices_list)
                else ""
            )
            ver_str = (f"unverified: {reason}" if reason else "unverified") if unv else "verified"
            writer.writerow(
                [
                    safe(u.get("question", "")),
                    safe(back_val),
                    " ".join(
                        f"[{r}]({targets[r]})" if r in targets else f"[{r}]"
                        for r in u.get("refs", [])
                    ),
                    "derived",
                    safe(choices_str),
                    safe(correct_str),
                    safe(ver_str),
                ]
            )
        return out.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "csv"
    raise ValueError("Choose markdown, html, csv for study cards/tables, or json for extraction")
