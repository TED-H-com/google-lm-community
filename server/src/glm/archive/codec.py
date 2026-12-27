"""Value encoding and content checksums shared by the writer, the reader and verification.

A row is a sequence of tagged values. The same canonical bytes feed the row digest whether a
value travels inline or as a stream of large-object chunks, and whether it is read from the
archive or back from a restored database, so checksums compare across all of them.

A table checksum is the row count plus the sum of the rows' SHA-256 digests modulo 2**256:
independent of row order (databases return rows in any order) and, unlike XOR, sensitive to
duplicated rows.
"""

import array
import hashlib
import json
import struct
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from glm.archive.errors import ArchiveDamaged

NULL, TEXT, NUMBER, BYTES, TIME, JSON, VECTOR, STREAM, TRUE, FALSE, DOUBLE = range(11)

# Logical column kinds; the dictionary maps Oracle data types onto these.
TEXT_KINDS = frozenset({"text"})
TIME_KINDS = frozenset({"date", "timestamp", "timestamp_tz", "timestamp_ltz"})
LOB_KINDS = frozenset({"clob", "blob"})
KINDS = frozenset(
    {"text", "number", "double", "raw", "boolean", "json", "vector", "clob", "blob"} | TIME_KINDS
)
VECTOR_FORMATS = frozenset("fdbB")
MODULUS = 1 << 256


class LobStream:
    """Placeholder for a large object whose bytes follow the row as chunk records."""

    __slots__ = ()


STREAMED = LobStream()


def varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def read_varint(data: bytes | memoryview, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data):
            raise ArchiveDamaged("Damaged archive: a value is cut short")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ArchiveDamaged("Damaged archive: invalid length")


def _vector_bytes(value: array.array) -> tuple[str, bytes]:
    if value.typecode not in VECTOR_FORMATS:
        raise ValueError(f"Unsupported vector storage {value.typecode!r}")
    copy = array.array(value.typecode, value)
    if sys.byteorder != "little" and copy.itemsize > 1:
        copy.byteswap()
    return value.typecode, copy.tobytes()


def _sized(tag: int, payload: bytes) -> bytes:
    return bytes((tag,)) + varint(len(payload)) + payload


def encode_value(kind: str, value: Any) -> bytes:
    """Bytes for one value inside a row record (large streamed objects use ``STREAMED``)."""
    if value is None:
        return b"\x00"
    if value is STREAMED:
        return bytes((STREAM,))
    if kind in ("text", "clob"):
        return _sized(TEXT, value.encode("utf-8"))
    if kind == "number":
        return _sized(NUMBER, str(value).encode("ascii"))
    if kind in ("raw", "blob"):
        return _sized(BYTES, bytes(value))
    if kind in TIME_KINDS:
        return _sized(TIME, value.encode("ascii"))
    if kind == "json":
        return _sized(JSON, value.encode("utf-8"))
    if kind == "vector":
        code, raw = _vector_bytes(value)
        return bytes((VECTOR,)) + code.encode() + varint(len(value)) + varint(len(raw)) + raw
    if kind == "boolean":
        return bytes((TRUE if value else FALSE,))
    if kind == "double":
        return bytes((DOUBLE,)) + struct.pack(">d", float(value))
    raise ValueError(f"Unknown column kind {kind}")


def decode_row(kinds: list[str], data: bytes) -> list[Any]:
    """Decode a row record; streamed large objects come back as ``STREAMED``."""
    view = memoryview(data)
    values: list[Any] = []
    pos = 0
    try:
        for kind in kinds:
            if kind not in KINDS:
                raise ArchiveDamaged(f"Damaged archive: unknown column kind {kind}")
            if pos >= len(view):
                raise ArchiveDamaged("Damaged archive: a row has too few values")
            tag = view[pos]
            pos += 1
            if tag == NULL:
                values.append(None)
            elif tag == STREAM:
                if kind not in LOB_KINDS:
                    raise ArchiveDamaged("Damaged archive: a stream in a non-LOB column")
                values.append(STREAMED)
            elif tag in (TRUE, FALSE):
                if kind != "boolean":
                    raise ArchiveDamaged("Damaged archive: value tag does not match column kind")
                values.append(tag == TRUE)
            elif tag == DOUBLE:
                if kind != "double":
                    raise ArchiveDamaged("Damaged archive: value tag does not match column kind")
                if pos + 8 > len(view):
                    raise ArchiveDamaged("Damaged archive: a value is cut short")
                values.append(struct.unpack(">d", view[pos : pos + 8])[0])
                pos += 8
            elif tag == VECTOR:
                if kind != "vector":
                    raise ArchiveDamaged("Damaged archive: value tag does not match column kind")
                if pos >= len(view):
                    raise ArchiveDamaged("Damaged archive: a value is cut short")
                code = chr(view[pos])
                pos += 1
                count, pos = read_varint(view, pos)
                size, pos = read_varint(view, pos)
                if code not in VECTOR_FORMATS:
                    raise ArchiveDamaged("Damaged archive: unknown vector storage")
                if pos + size > len(view):
                    raise ArchiveDamaged("Damaged archive: a value is cut short")
                vector = array.array(code)
                vector.frombytes(bytes(view[pos : pos + size]))
                if sys.byteorder != "little" and vector.itemsize > 1:
                    vector.byteswap()
                if len(vector) != count:
                    raise ArchiveDamaged("Damaged archive: vector length")
                pos += size
                values.append(vector)
            elif tag in (TEXT, NUMBER, BYTES, TIME, JSON):
                expected_kind = (
                    (tag == TEXT and kind in ("text", "clob"))
                    or (tag == NUMBER and kind == "number")
                    or (tag == BYTES and kind in ("raw", "blob"))
                    or (tag == TIME and kind in TIME_KINDS)
                    or (tag == JSON and kind == "json")
                )
                if not expected_kind:
                    raise ArchiveDamaged("Damaged archive: value tag does not match column kind")
                size, pos = read_varint(view, pos)
                if pos + size > len(view):
                    raise ArchiveDamaged("Damaged archive: a value is cut short")
                raw = bytes(view[pos : pos + size])
                pos += size
                if tag == BYTES:
                    values.append(raw)
                elif tag == NUMBER:
                    dec = Decimal(raw.decode("ascii"))
                    if not dec.is_finite():
                        raise ArchiveDamaged("Damaged archive: invalid number")
                    values.append(dec)
                elif tag == TIME:
                    values.append(raw.decode("ascii"))
                elif tag == JSON:
                    text = raw.decode("utf-8")
                    canonical_json(text)
                    values.append(text)
                else:
                    values.append(raw.decode("utf-8"))
            else:
                raise ArchiveDamaged("Damaged archive: unknown value tag")
    except (
        UnicodeDecodeError,
        ArithmeticError,
        struct.error,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        AttributeError,
        RecursionError,
    ) as exc:
        if isinstance(exc, ArchiveDamaged):
            raise
        raise ArchiveDamaged("Damaged archive: a value cannot be decoded") from exc
    if pos != len(view):
        raise ArchiveDamaged("Damaged archive: a row has too many values")
    return values


def _reject_json_constant(constant: str) -> Any:
    raise ArchiveDamaged(f"Damaged archive: invalid JSON constant {constant}")


def _canonical_json_value(value: Any) -> str:
    if isinstance(value, dict):
        items = sorted(value.items())
        return (
            "{"
            + ",".join(
                f"{json.dumps(k, ensure_ascii=False)}:{_canonical_json_value(v)}" for k, v in items
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json_value(v) for v in value) + "]"
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ArchiveDamaged("Damaged archive: invalid JSON number")
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def parse_json(text: str) -> Any:
    """Exact JSON numbers: decimals stay ``Decimal``; very long integers become ``Decimal``."""
    # Bound parser allocations before decoding a sender-controlled JSON cell.
    if len(text) > 1024 * 1024:
        raise ArchiveDamaged("Damaged archive: JSON value exceeds size limit")
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 64:
                raise ArchiveDamaged("Damaged archive: JSON nesting exceeds limit")
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_int=lambda s: int(s) if len(s.lstrip("-")) <= 18 else Decimal(s),
            parse_constant=_reject_json_constant,
        )
    except (ValueError, TypeError, RecursionError, ArithmeticError) as exc:
        if isinstance(exc, ArchiveDamaged):
            raise
        raise ArchiveDamaged("Damaged archive: invalid JSON value") from exc


def canonical_json(text: str) -> bytes:
    """Key order aside, the same JSON value always yields the same bytes."""
    try:
        return _canonical_json_value(parse_json(text)).encode("utf-8")
    except (ValueError, TypeError, RecursionError, ArithmeticError) as exc:
        if isinstance(exc, ArchiveDamaged):
            raise
        raise ArchiveDamaged("Damaged archive: invalid JSON value") from exc


def component(kind: str, value: Any) -> bytes:
    """Canonical bytes of one value for the row digest."""
    if value is None:
        return b"\x00"
    try:
        if kind in LOB_KINDS:
            data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            return bytes((STREAM,)) + hashlib.sha256(data).digest()
        if kind == "json":
            return _sized(JSON, canonical_json(value))
        return encode_value(kind, value)
    except (ValueError, TypeError, RecursionError, ArithmeticError, AttributeError) as exc:
        if isinstance(exc, ArchiveDamaged):
            raise
        raise ArchiveDamaged("Damaged archive: a value cannot be encoded") from exc


class RowDigest:
    """SHA-256 over the canonical bytes of a row's values in column order.

    A streamed large object contributes the digest of its content, filled in when its chunks
    have been seen, so inline and streamed copies of the same value hash identically.
    """

    __slots__ = ("_lob", "_parts", "_pending")

    def __init__(self) -> None:
        self._parts: list[bytes | None] = []
        self._pending: list[int] = []
        self._lob: Any = None

    def value(self, kind: str, value: Any) -> None:
        self._parts.append(component(kind, value))

    def streamed(self) -> None:
        self._pending.append(len(self._parts))
        self._parts.append(None)

    def lob_start(self) -> None:
        self._lob = hashlib.sha256()

    def lob_part(self, data: bytes) -> None:
        self._lob.update(data)

    def lob_end(self) -> None:
        index = self._pending.pop(0)
        self._parts[index] = bytes((STREAM,)) + self._lob.digest()
        self._lob = None

    def digest(self) -> bytes:
        if self._pending:
            raise ArchiveDamaged("Damaged archive: a large object is missing its content")
        return hashlib.sha256(b"".join(p for p in self._parts if p is not None)).digest()


@dataclass
class TableSum:
    rows: int = 0
    total: int = 0

    def add(self, digest: bytes) -> None:
        self.rows += 1
        self.total = (self.total + int.from_bytes(digest, "big")) % MODULUS

    @property
    def checksum(self) -> str:
        return f"{self.total:064x}"

    def summary(self) -> dict[str, Any]:
        return {"rows": self.rows, "checksum": self.checksum}
