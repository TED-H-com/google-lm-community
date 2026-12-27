"""One module per kind; the protocol is plan → generate → validate → render hints."""

import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from glm.answer.quotes import verified_ranges
from glm.discovery import modules
from glm.studio.types import Parameters, Unit

_UNITS_ARRAY_RE = re.compile(r'"units"\s*:\s*\[')

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_NAMES_PAT = "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))
_ISO_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})[-/](0?[1-9]|1[0-2])(?:[-/](0?[1-9]|[12]\d|3[01]))?(?!\d)"
)
_CJK_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})\s*年\s*(0?[1-9]|1[0-2])\s*月"
    r"(?:\s*(0?[1-9]|[12]\d|3[01])\s*[日號号])?"
)
_DMY_DATE_RE = re.compile(
    rf"(?<!\d)(0?[1-9]|[12]\d|3[01])\s+({_MONTH_NAMES_PAT})\.?[,]?\s+(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
_MDY_DATE_RE = re.compile(
    rf"(?<![A-Za-z])({_MONTH_NAMES_PAT})\.?\s+(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?[,]?\s+(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
_MY_DATE_RE = re.compile(
    rf"(?<![A-Za-z])({_MONTH_NAMES_PAT})\.?[,]?\s+(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
_CJK_MD_DATE_RE = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])\s*月\s*(0?[1-9]|[12]\d|3[01])\s*[日號号]")
_EN_MD_DATE_RE = re.compile(
    rf"(?<![A-Za-z])({_MONTH_NAMES_PAT})\.?\s+(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?(?!\d)",
    re.IGNORECASE,
)


def _scan_numbers_and_dates(
    raw_text: str,
) -> tuple[list[Decimal], list[tuple[int | None, int, int | None]]]:
    """Scan NFKC-normalized text character-by-character for numbers and structured dates."""
    s = unicodedata.normalize("NFKC", raw_text)
    dates: list[tuple[int | None, int, int | None]] = []
    date_spans: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(start < e and end > st for st, e in date_spans)

    for m in _ISO_DATE_RE.finditer(s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None
        dates.append((y, mo, d))
        date_spans.append((m.start(), m.end()))
    for m in _CJK_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None
        dates.append((y, mo, d))
        date_spans.append((m.start(), m.end()))
    for m in _DMY_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        d, mo, y = int(m.group(1)), _MONTHS[m.group(2).lower()], int(m.group(3))
        dates.append((y, mo, d))
        date_spans.append((m.start(), m.end()))
    for m in _MDY_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        mo, d, y = _MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3))
        dates.append((y, mo, d))
        date_spans.append((m.start(), m.end()))
    for m in _MY_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        mo, y = _MONTHS[m.group(1).lower()], int(m.group(2))
        dates.append((y, mo, None))
        date_spans.append((m.start(), m.end()))
    for m in _CJK_MD_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        mo, d = int(m.group(1)), int(m.group(2))
        dates.append((None, mo, d))
        date_spans.append((m.start(), m.end()))
    for m in _EN_MD_DATE_RE.finditer(s):
        if _overlaps(m.start(), m.end()):
            continue
        mo, d = _MONTHS[m.group(1).lower()], int(m.group(2))
        dates.append((None, mo, d))
        date_spans.append((m.start(), m.end()))

    numbers: list[Decimal] = []
    n = len(s)
    i = 0
    while i < n:
        if _overlaps(i, i + 1) or not s[i].isdigit():
            i += 1
            continue
        start = i
        buf: list[str] = []
        has_dot = False
        while i < n and not _overlaps(i, i + 1):
            ch = s[i]
            if ch.isdigit():
                buf.append(ch)
                i += 1
            elif ch in {",", "_"} and i + 3 < n and s[i + 1 : i + 4].isdigit():
                if i + 4 == n or not s[i + 4].isdigit():
                    i += 1
                else:
                    break
            elif ch == "." and not has_dot and i + 1 < n and s[i + 1].isdigit():
                # Avoid treating multi-dot version strings like 1.2.3 as a single decimal.
                j = i + 1
                while j < n and s[j].isdigit():
                    j += 1
                if j < n and s[j] == "." and j + 1 < n and s[j + 1].isdigit():
                    break
                has_dot = True
                buf.append(".")
                i += 1
            else:
                break
        num_str = "".join(buf)
        if num_str:
            with_k = False
            if i < n and s[i] in {"k", "K"} and (i + 1 == n or not s[i + 1].isalpha()):
                with_k = True
            try:
                val = Decimal(num_str).normalize()
                # A leading sign belongs to the number; a hyphen in an identifier
                # (SHA-256) or a range (12-35) does not.
                if (
                    start
                    and s[start - 1] in {"-", "−"}
                    and (start < 2 or not s[start - 2].isascii() or not s[start - 2].isalnum())
                ):
                    val = -val
                if with_k:
                    val = (val * Decimal(1000)).normalize()
                numbers.append(val)
            except InvalidOperation:
                pass
        if i == start:
            i += 1
    return numbers, dates


def check_unit_figures(
    unit: dict[str, Any], cited_pieces: list[str] | dict[int, str]
) -> str | None:
    """Verify every figure and date across all model-written fields against cited text."""
    if not cited_pieces:
        return None
    piece_list = list(cited_pieces.values()) if isinstance(cited_pieces, dict) else cited_pieces
    # Whitespace alone can join date fragments from unrelated passages or quotes.
    cited_text = "\n\0\n".join(piece_list)
    if not cited_text.strip():
        return None
    passage_nums_list, passage_dates_list = _scan_numbers_and_dates(cited_text)
    passage_nums: set[Decimal] = set(passage_nums_list)
    passage_dates: set[tuple[int | None, int, int | None]] = set()
    for y, mo, d in passage_dates_list:
        passage_dates.add((y, mo, d))
        if y is not None:
            passage_dates.add((y, mo, None))
        if d is not None:
            passage_dates.add((None, mo, d))

    date_val = str(unit.get("date") or "").strip()
    if date_val and date_val.lower() not in {
        "unknown",
        "未知",
        "無",
        "n/a",
        "none",
        "unspecified",
        "undated",
    }:
        d_nums, d_dates = _scan_numbers_and_dates(date_val)
        if not d_nums and not d_dates:
            norm_cited = unicodedata.normalize("NFKC", cited_text).lower()
            norm_date = unicodedata.normalize("NFKC", date_val).lower()
            if norm_date not in norm_cited:
                return f"date '{date_val}' not found in cited passages"

    fields_to_scan: list[str] = []
    for key in ("date", "question", "subject", "dimension", "text"):
        val = unit.get(key)
        if isinstance(val, str) and val.strip():
            if key == "date" and val.strip().lower() in {
                "unknown",
                "未知",
                "無",
                "n/a",
                "none",
                "unspecified",
                "undated",
            }:
                continue
            fields_to_scan.append(val)
    choices = unit.get("choices")
    if isinstance(choices, list):
        for c in choices:
            if isinstance(c, str) and c.strip():
                fields_to_scan.append(c)

    for field_text in fields_to_scan:
        u_nums, u_dates = _scan_numbers_and_dates(field_text)
        for y, mo, d in u_dates:
            if (y, mo, d) not in passage_dates:
                y_str = f"{y:04d}-" if y is not None else ""
                date_str = f"{y_str}{mo:02d}" + (f"-{d:02d}" if d is not None else "")
                return f"date {date_str} not supported by cited passages"
        for num in u_nums:
            if (
                field_text == date_val
                and date_val.isdecimal()
                and any(y == num for y, _, _ in passage_dates)
            ):
                continue
            if num not in passage_nums:
                return f"figure {format(num, 'f')} not found in cited passages"
    return None


def verify_unit(
    unit: dict[str, Any], passage_texts: dict[int, str] | None
) -> tuple[list[int], list[dict[str, Any]], str | None]:
    """Verify each ref's quote via glm.answer.quotes and verify all figures in the unit."""
    raw_refs = [int(r) for r in unit.get("refs", [])]
    quotes_val = unit.get("quotes")
    raw_quotes: list[dict[str, Any]] = list(quotes_val) if isinstance(quotes_val, list) else []
    if not passage_texts:
        return [], [], "original passage text unavailable for quote verification"

    verified_refs: list[int] = []
    verified_quotes: list[dict[str, Any]] = []
    quote_reasons: list[str] = []
    warnings: list[str] = []

    for r in raw_refs:
        p_text = passage_texts.get(r)
        if not p_text:
            quote_reasons.append(f"passage [{r}] is empty or missing")
            continue
        r_quotes = [
            q
            for q in raw_quotes
            if isinstance(q, dict)
            and (q.get("marker") == r or q.get("ref") == r)
            and q.get("quote")
        ]
        if r_quotes:
            norm_r_quotes = [{"marker": r, "quote": q["quote"]} for q in r_quotes]
            spans = verified_ranges(p_text, r, norm_r_quotes, warnings)
        else:
            spans = []
        if spans:
            if r not in verified_refs:
                verified_refs.append(r)
            for start, end in dict.fromkeys(spans):
                verified_quotes.append({"marker": r, "quote": p_text[start:end]})
        if not spans or len(spans) != len(r_quotes):
            quote_reasons.append(f"quote for ref [{r}] not found in passage [{r}]")

    cited_pieces = [passage_texts[r] for r in (verified_refs or raw_refs) if r in passage_texts]
    fig_reason = check_unit_figures(unit, cited_pieces)
    if not verified_refs:
        reason = "; ".join(quote_reasons) or "no verified quote in cited passages"
        if fig_reason:
            reason = f"{reason}; {fig_reason}"
        return [], [], reason
    reasons: list[str] = []
    if quote_reasons:
        reasons.extend(quote_reasons)
    if fig_reason:
        reasons.append(fig_reason)
    if reasons:
        return verified_refs, verified_quotes, "; ".join(reasons)
    return verified_refs, verified_quotes, None


def is_unit_unverified(unit: dict[str, Any], passage_texts: dict[int, str] | None) -> bool:
    """Return True if quote verification or normalized figure verification fails."""
    _, _, reason = verify_unit(unit, passage_texts)
    return reason is not None


_CHILDREN_ARRAY_RE = re.compile(r'"children"\s*:\s*\[')
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def _recover_partial_tree_unit(fragment: str, depth: int = 0) -> dict | None:
    """Recover a tree unit cut inside its 'children': [...] array (recursively across levels)."""
    if depth > 8:
        return None
    match = _CHILDREN_ARRAY_RE.search(fragment)
    if not match:
        return None
    decoder = json.JSONDecoder()
    pos = match.end()
    children: list[dict] = []
    while pos < len(fragment):
        while pos < len(fragment) and fragment[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(fragment) or fragment[pos] == "]":
            break
        try:
            child_obj, next_pos = decoder.raw_decode(fragment, pos)
        except json.JSONDecodeError:
            sub_recovered = _recover_partial_tree_unit(fragment[pos:], depth + 1)
            if sub_recovered is not None:
                children.append(sub_recovered)
            break
        if isinstance(child_obj, dict):
            children.append(child_obj)
        pos = next_pos
    if not children and depth == 0:
        return None
    prefix = fragment[: match.start()].rstrip().rstrip(",")
    candidate = f'{prefix}, "children": {json.dumps(children, ensure_ascii=False)}}}'
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def extract_unit_dicts(raw: str) -> tuple[list[dict], bool]:
    """Parse {"units": [...]} or recover complete unit objects before a truncation point."""
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        fenced = _FENCED_JSON_RE.search(raw)
        if fenced:
            try:
                fenced_data = json.loads(fenced.group(1))
                if isinstance(fenced_data, dict) and isinstance(fenced_data.get("units"), list):
                    return fenced_data["units"], False
            except json.JSONDecodeError:
                pass
        match = _UNITS_ARRAY_RE.search(cleaned)
        if not match:
            raise ValueError("Return an object containing a units array") from None
        decoder = json.JSONDecoder()
        pos = match.end()
        units: list[dict] = []
        closed = False
        while pos < len(cleaned):
            while pos < len(cleaned) and cleaned[pos] in " \t\r\n,":
                pos += 1
            if pos >= len(cleaned):
                break
            if cleaned[pos] == "]":
                closed = True
                break
            try:
                obj, next_pos = decoder.raw_decode(cleaned, pos)
            except json.JSONDecodeError:
                recovered = _recover_partial_tree_unit(cleaned[pos:])
                if recovered is not None:
                    units.append(recovered)
                break
            if isinstance(obj, dict):
                units.append(obj)
            pos = next_pos
        return units, not closed
    if not isinstance(data, dict) or not isinstance(data.get("units"), list):
        raise ValueError("Return an object containing a units array")
    return data["units"], False


class ArtifactKind(Protocol):
    @property
    def name(self) -> str: ...

    def label(self, language: str) -> str: ...
    def plan(self, parameters: Parameters) -> list[str]: ...
    def generate(self, section: str) -> str: ...
    def validate(
        self, raw: str, allowed: set[int], passage_texts: dict[int, str] | None = None
    ) -> tuple[list[dict], int]: ...
    def render_hints(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Kind:
    name: str
    en: str
    zh: str
    sections: tuple[str, ...]
    instructions: str
    view: str = "document"
    section_instructions: dict[str, str] | None = None

    def label(self, language: str) -> str:
        return self.zh if language == "zh-Hant" else self.en

    def plan(self, parameters: Parameters) -> list[str]:
        return list(self.sections)

    def generate(self, section: str) -> str:
        if self.section_instructions and section in self.section_instructions:
            return f"Create {self.name}, section {section}. {self.section_instructions[section]}"
        return f"Create {self.name}, section {section}. {self.instructions}"

    def validate(
        self, raw: str, allowed: set[int], passage_texts: dict[int, str] | None = None
    ) -> tuple[list[dict], int]:
        raw_units, truncated = extract_unit_dicts(raw)
        if not raw_units and truncated:
            raise ValueError("Truncated JSON before any complete unit")
        result, dropped = [], 1 if truncated else 0

        def clean(value: dict, depth: int = 0) -> dict:
            if depth > 8:
                raise ValueError("Tree exceeds eight levels")
            unit = Unit.model_validate(value)
            if not unit.refs or not set(unit.refs) <= allowed:
                raise ValueError("Citation outside supplied evidence")
            if self.view in {"flashcards", "quiz", "faq"} and not unit.question:
                raise ValueError("Question is required")
            if self.view == "quiz" and (not unit.choices or unit.correct is None):
                raise ValueError("Quiz requires choices and a correct index")
            if self.view == "timeline" and not unit.date:
                raise ValueError("Timeline requires a date (or explicit unknown)")
            if self.view == "comparison" and (not unit.subject or not unit.dimension):
                raise ValueError("Comparison requires subject and dimension")
            if self.view == "audio" and unit.speaker is None:
                raise ValueError("Use integer speaker 1 or 2")
            children = [clean(child.model_dump(), depth + 1) for child in unit.children]
            dumped = unit.model_dump(exclude_none=True)
            dumped.pop("unverified", None)
            dumped.pop("unverified_reason", None)
            if self.view != "comparison":
                dumped.pop("subject", None)
                dumped.pop("dimension", None)
            if self.view != "timeline":
                dumped.pop("date", None)
            if self.view != "audio":
                dumped.pop("speaker", None)
            if self.view != "quiz":
                dumped.pop("choices", None)
                dumped.pop("correct", None)
            v_refs, v_quotes, unverified_reason = verify_unit(dumped, passage_texts)
            dumped["refs"] = v_refs
            if v_quotes:
                dumped["quotes"] = v_quotes
            else:
                dumped.pop("quotes", None)
            if unverified_reason is not None:
                dumped["unverified"] = True
                dumped["unverified_reason"] = unverified_reason
            return {**dumped, "children": children}

        def append_flat(cleaned: dict) -> None:
            if self.view == "mind_map":
                result.append(cleaned)
                return
            nested = cleaned.pop("children", [])
            result.append({**cleaned, "children": []})
            for child in nested:
                append_flat(child)

        for value in raw_units:
            try:
                append_flat(clean(value))
            except (ValueError, TypeError, RecursionError):
                dropped += 1
        return result, dropped

    def render_hints(self) -> dict[str, Any]:
        return {"view": self.view, "parameters": Parameters.model_json_schema()}


def kinds() -> dict[str, ArtifactKind]:
    return {m.kind.name: m.kind for m in modules("glm.studio.kinds") if hasattr(m, "kind")}
