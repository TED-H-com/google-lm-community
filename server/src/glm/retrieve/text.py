"""Bounded literal ACCUM terms for WORLD_LEXER; user input never becomes query syntax."""

import re
import unicodedata

HAN = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0003134f"
_NON_HAN_WORD = f"(?:(?![{HAN}])[^\\W_])"
_MARKS = "".join(chr(cp) for cp in range(0x110000) if unicodedata.category(chr(cp)).startswith("M"))
PARTS = re.compile(f"[{HAN}]+|{_NON_HAN_WORD}(?:{_NON_HAN_WORD}|[{_MARKS}])*", re.UNICODE)
COMPOUND = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:[-./:_][A-Za-z0-9]+)+(?![A-Za-z0-9_])")
QUOTED = re.compile(
    r'"([^"\n]+)"|“([^”\n]+)”|「([^」\n]+)」|『([^』\n]+)』|`([^`\n]+)`|(?<!\w)\x27([^\x27\n]+)\x27'
)
TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"https?://[^\s\"<>`”」』\x27，。！？；：（）()\[\]]+"
    r"|(?:~?/|\.\.?/)[^\s\"<>`”」』\x27，。！？；：（）()\[\]]+"
    r"|--[A-Za-z0-9_-]+"
    r"|[A-Za-z0-9_]+(?:[./:@-][A-Za-z0-9_]+)+"
    r"|[A-Za-z0-9_]+"
    r")(?![A-Za-z0-9_])"
)
STOP = frozenset(
    (
        "a an and are as at be by for from in is it of on or that the this to "
        "was were with not about what how why does do can which when where who"
    ).split()
)
STOP |= frozenset(
    "需要 如何 為什 什麼 多久 哪一 一種 有什 之間 多少 可以 是否 以及 我們 它的 這個 那個".split()
)


def _is_compound_identifier(token: str) -> bool:
    if any(sep in token for sep in ("_", ".", "/", ":")):
        return True
    parts = token.split("-")
    return any(
        any(c.isdigit() for c in p) or (len(p) >= 2 and p.isupper() and p.isalpha()) for p in parts
    )


def _is_identifier_token(token: str) -> bool:
    if token.startswith(("http://", "https://", "--")):
        return True
    if "_" in token or any(sep in token for sep in ("/", ":", "@", ".")):
        return True
    if "-" in token:
        parts = token.split("-")
        return any(
            any(c.isdigit() for c in p) or (len(p) >= 2 and p.isupper() and p.isalpha())
            for p in parts
        )
    if any(c.isdigit() for c in token):
        return True
    if len(token) >= 2 and token.isalpha() and token.isupper():
        return True
    if any(a.islower() and b.isupper() for a, b in zip(token, token[1:], strict=False)):
        return True
    if sum(c.isupper() for c in token) >= 2 and any(c.islower() for c in token):
        return True
    return False


def protected(text: str) -> set[str]:
    result = {
        inner
        for m in QUOTED.finditer(text)
        if (inner := next((g.strip() for g in m.groups() if g is not None), ""))
    }
    for match in TOKEN.finditer(text):
        word = match.group().rstrip(".,;:!?")
        if word and _is_identifier_token(word):
            result.add(word)
    return result


def contains_literal(text: str, literal: str) -> bool:
    """A complete identifier cannot be replaced by a longer look-alike token."""
    if TOKEN.fullmatch(literal):
        return literal in {m.group().rstrip(".,;:!?") for m in TOKEN.finditer(text)}
    # Quoted phrases can include spaces and non-Latin text. Their content stays exact.
    return literal in text


def identifier_only(text: str) -> bool:
    keep = protected(text)
    if not keep:
        return False
    remainder = text
    for literal in sorted(keep, key=len, reverse=True):
        remainder = remainder.replace(literal, " ")
    return not any(c.isalpha() for c in remainder)


def phrases(text: str, limit: int = 16) -> list[tuple[str, ...]]:
    text = unicodedata.normalize("NFC", text)
    result: list[tuple[str, ...]] = []
    for match in COMPOUND.finditer(text):
        if match.start() > 16000:
            break
        raw = match.group()
        if len(raw.encode()) > 256 or not _is_compound_identifier(raw):
            continue
        parts = tuple(re.split(r"[-./:_]+", raw))
        if (
            2 <= len(parts) <= 8
            and all(p and p.isascii() and p.isalnum() and len(p.encode()) <= 64 for p in parts)
            and parts not in result
        ):
            result.append(parts)
            if len(result) == limit:
                break
    return result


def terms(text: str, limit: int = 64) -> list[str]:
    text = unicodedata.normalize("NFC", text)
    result: list[str] = []
    for match in PARTS.finditer(text):
        if match.start() > 16000:
            break
        word = match.group()
        pieces = (
            [word[i : i + 2] for i in range(len(word) - 1)]
            if re.fullmatch(f"[{HAN}]+", word) and len(word) > 1
            else [word]
        )
        for piece in pieces:
            # Ignore oversize Oracle Text tokens; never truncate an identifier.
            if len(piece.encode()) <= 64 and piece.lower() not in STOP and piece not in result:
                result.append(piece)
                if len(result) == limit:
                    return result
    return result


def oracle_query(text: str) -> str | None:
    text = unicodedata.normalize("NFC", text)
    literals: list[str] = []
    byte_count = 0
    for group in phrases(text):
        phrase = "(" + " ".join("{" + part + "}" for part in group) + ")*8"
        cost = len(phrase.encode()) + int(bool(literals))
        if byte_count + cost < 3900:
            literals.append(phrase)
            byte_count += cost
    for term in terms(text):
        variants = [term]
        decomposed = unicodedata.normalize("NFD", term)
        if decomposed != term:
            variants.append(decomposed)
        for variant in variants:
            literal = "{" + variant + "}"
            if literal in literals:
                continue
            cost = len(literal.encode()) + int(bool(literals))
            # Preserve the existing limit for typed terms; an NFD variant may use
            # the final byte when the complete query still fits the 3,900-byte limit.
            limit = 3900 if variant != term else 3899
            if byte_count + cost > limit:
                if variant != term:
                    continue
                return ",".join(literals) if literals else None
            literals.append(literal)
            byte_count += cost
    return ",".join(literals) if literals else None
