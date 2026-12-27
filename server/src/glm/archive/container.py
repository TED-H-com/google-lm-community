"""The archive file: one stream, written and read without holding a table or object in memory.

File layout::

    preamble   b"GLMARC\\x00\\x01" (format 1) + 1 flags byte (bit 0: encrypted)
    plain      deflate(records) + SHA-256 of every preceding byte of the file
    encrypted  encryption header + STREAM segments of deflate(records)   (see glm.archive.crypto)

Records are ``kind (1 byte) | length (LEB128) | payload``::

    H  header JSON: format, software, notebook, snapshot, migrations, embedding sets, tables
    T  table start JSON {"table": name}
    R  one row: tagged values in the header's column order (glm.archive.codec)
    L  a chunk of the next streamed large object (UTF-8 for CLOB, raw bytes for BLOB)
    M  end of that large object
    E  table end JSON {"table", "rows", "checksum"}
    Z  trailer JSON {"tables": {name: {"rows", "checksum"}}, ...}; the last record

The header and trailer together are the manifest. Readers verify row digests against every
``E`` record, the trailer against the header, and the whole file against its checksum (plain)
or segment authentication (encrypted); damage and truncation raise distinct errors.
"""

import codecs
import hashlib
import json
import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, BinaryIO

from glm.archive import crypto
from glm.archive.codec import (
    KINDS,
    LOB_KINDS,
    STREAMED,
    RowDigest,
    TableSum,
    decode_row,
    encode_value,
    varint,
)
from glm.archive.errors import (
    ArchiveDamaged,
    ArchiveError,
    ArchiveNotEncrypted,
    ArchiveTruncated,
    PassphraseRequired,
    UnsupportedArchive,
)

MAGIC = b"GLMARC\x00\x01"
FORMAT = "google-lm-notebook-archive"
FORMAT_VERSION = 1
ENCRYPTED = 0x01
RAW_CHUNK = 256 * 1024
PIECE = 1024 * 1024
MAX_RECORD = 16 * 1024 * 1024
MAX_LOB_BYTES = 4 * 1024**3
MAX_RECORDS = 25_000_000
MAX_INFLATED_BYTES = 25 * 1024**3
MAX_METADATA_BYTES = 1024 * 1024
MAX_TABLES = 1024
MAX_COLUMNS = 1024
MAX_NESTING = 64
_IDENT_RE = re.compile(r"^[A-Z][A-Z0-9_$#]{0,127}$")


def dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class ArchiveWriter:
    """Push records, pull file bytes with ``take()``; output is buffered at most a few chunks."""

    def __init__(self, passphrase: str | None = None, cost: crypto.KdfCost | None = None) -> None:
        self.encrypted = passphrase is not None
        preamble = MAGIC + bytes((ENCRYPTED if self.encrypted else 0,))
        self._out = bytearray(preamble)
        self._zlib = zlib.compressobj(6)
        self._sha = hashlib.sha256(preamble)
        self._enc: crypto.Encryptor | None = None
        if passphrase is not None:
            self._enc = crypto.Encryptor(preamble, passphrase, cost)
            self._out += self._enc.header
        self.size = 0
        self._table: str | None = None
        self._sum = TableSum()
        self._row: RowDigest | None = None
        self._kinds: list[str] = []
        self._streams = 0
        self.summaries: dict[str, dict[str, Any]] = {}
        self._finished = False

    # -- low level -------------------------------------------------------------------------
    def _record(self, kind: bytes, payload: bytes) -> None:
        self._emit(self._zlib.compress(kind + varint(len(payload)) + payload))

    def _emit(self, compressed: bytes) -> None:
        if not compressed:
            return
        if self._enc is not None:
            self._out += self._enc.update(compressed)
        else:
            self._sha.update(compressed)
            self._out += compressed

    def take(self) -> bytes:
        data = bytes(self._out)
        self._out.clear()
        self.size += len(data)
        return data

    @property
    def pending(self) -> int:
        return len(self._out)

    # -- structure -------------------------------------------------------------------------
    def header(self, header: dict[str, Any]) -> None:
        self._record(b"H", dumps(header))

    def begin_table(self, name: str, kinds: list[str]) -> None:
        if self._table is not None:
            raise RuntimeError("Previous table not ended")
        self._table, self._kinds, self._sum = name, kinds, TableSum()
        self._record(b"T", dumps({"table": name}))

    def row(self, values: list[Any]) -> None:
        """Write a row; ``STREAMED`` values must then be supplied with lob_chunk/lob_end."""
        if self._streams:
            raise RuntimeError("Previous row still has large objects to write")
        digest = RowDigest()
        parts = []
        for kind, value in zip(self._kinds, values, strict=True):
            if value is STREAMED:
                digest.streamed()
                self._streams += 1
            else:
                digest.value(kind, value)
            parts.append(encode_value(kind, value))
        self._row = digest
        self._record(b"R", b"".join(parts))
        if not self._streams:
            self._finish_row()

    def lob_chunk(self, data: bytes) -> None:
        assert self._row is not None and self._streams
        if self._row._lob is None:
            self._row.lob_start()
        if data:
            self._row.lob_part(data)
            self._record(b"L", data)

    def lob_end(self) -> None:
        assert self._row is not None and self._streams
        if self._row._lob is None:
            self._row.lob_start()
        self._row.lob_end()
        self._record(b"M", b"")
        self._streams -= 1
        if not self._streams:
            self._finish_row()

    def _finish_row(self) -> None:
        assert self._row is not None
        self._sum.add(self._row.digest())
        self._row = None

    def end_table(self) -> dict[str, Any]:
        if self._table is None or self._streams:
            raise RuntimeError("No complete table to end")
        summary = self._sum.summary()
        self._record(b"E", dumps({"table": self._table, **summary}))
        self.summaries[self._table] = summary
        self._table = None
        return summary

    def finish(self, trailer: dict[str, Any]) -> None:
        if self._table is not None:
            raise RuntimeError("Table not ended")
        self._record(b"Z", dumps({**trailer, "tables": self.summaries}))
        self._emit(self._zlib.flush())
        if self._enc is not None:
            self._out += self._enc.finish()
        else:
            self._out += self._sha.digest()
        self._finished = True


@dataclass
class TableInfo:
    name: str
    columns: list[dict[str, Any]]
    kinds: list[str] = field(default_factory=list)


class ArchiveReader:
    """Pull-based reader over a binary file object; validates as it goes.

    Use ``header`` after construction, iterate ``tables()``; for each table iterate
    ``rows()``. A row's ``STREAMED`` values must be read in column order with ``lob()``
    (unread chunks are skipped automatically). ``trailer`` is set after the last table.
    """

    def __init__(
        self,
        file: BinaryIO,
        passphrase: str | None = None,
        *,
        max_record_bytes: int = MAX_RECORD,
        max_lob_bytes: int = MAX_LOB_BYTES,
        max_records: int = MAX_RECORDS,
        max_inflated_bytes: int = MAX_INFLATED_BYTES,
    ) -> None:
        self._file = file
        self.bytes_read = 0
        self.inflated_bytes = 0
        self.records_read = 0
        self._max_record_bytes = max_record_bytes
        self._max_lob_bytes = max_lob_bytes
        self._max_records = max_records
        self._max_inflated_bytes = max_inflated_bytes
        preamble = self._read_raw(len(MAGIC) + 1)
        if len(preamble) < len(MAGIC) + 1 or preamble[: len(MAGIC) - 1] != MAGIC[:-1]:
            raise UnsupportedArchive("This file is not a google-lm notebook archive")
        if preamble[len(MAGIC) - 1] != MAGIC[-1]:
            raise UnsupportedArchive(
                f"This archive uses file format {preamble[len(MAGIC) - 1]}; this version of "
                f"google-lm reads format {MAGIC[-1]}. Install a newer google-lm to read it."
            )
        flags = preamble[-1]
        if flags & ~ENCRYPTED:
            raise ArchiveDamaged("Damaged archive: unknown flags in the file preamble")
        self.encrypted = bool(flags & ENCRYPTED)
        self._sha = hashlib.sha256(preamble)
        self._dec: crypto.Decryptor | None = None
        if self.encrypted:
            if passphrase is None:
                raise PassphraseRequired("This archive is encrypted: supply its passphrase")
            crypto.normalize(passphrase)
            header = self._read_raw(crypto.HEADER_SIZE)
            self._dec = crypto.Decryptor(preamble, header, passphrase)
        elif passphrase is not None:
            raise ArchiveNotEncrypted("This archive is not encrypted: do not supply a passphrase")
        self._zlib = zlib.decompressobj()
        self._pieces = self._decompressed()
        self._buf = bytearray()
        self._pos = 0
        self._ended = False
        kind, payload = self._next_record()
        if kind != b"H":
            raise ArchiveDamaged("Damaged archive: the header record is missing")
        self.header: dict[str, Any] = self._json(payload)
        if self.header.get("format") != FORMAT:
            raise UnsupportedArchive("This file is not a google-lm notebook archive")
        if self.header.get("format_version") != FORMAT_VERSION:
            raise UnsupportedArchive("Unsupported archive format version; upgrade google-lm")
        self._validate_header_fields()
        self._table_infos = self._parse_table_infos()
        self.trailer: dict[str, Any] | None = None
        self._lob_pending = 0
        self._row_digest: RowDigest | None = None

    def _validate_header_fields(self) -> None:
        for key in ("notebook", "software", "snapshot"):
            if key in self.header and not isinstance(self.header[key], dict):
                raise ArchiveDamaged(f"Damaged archive: invalid {key} in header")
        for key in ("schema_version", "rows_total"):
            if key in self.header and (
                type(self.header[key]) is not int or not 0 <= self.header[key] <= MAX_RECORDS
            ):
                raise ArchiveDamaged(f"Damaged archive: invalid {key} in header")
        for key in ("without_credentials",):
            if key in self.header and type(self.header[key]) is not bool:
                raise ArchiveDamaged(f"Damaged archive: invalid {key} in header")
        for key in ("created_at",):
            if key in self.header and not isinstance(self.header[key], str):
                raise ArchiveDamaged(f"Damaged archive: invalid {key} in header")
        for section, keys in (
            ("notebook", ("id", "title", "created_at", "slug")),
            ("software", ("name", "version")),
            ("snapshot", ("at",)),
        ):
            value = self.header.get(section, {})
            if any(k in value and not isinstance(value[k], str) for k in keys):
                raise ArchiveDamaged(f"Damaged archive: invalid {section} in header")
        scn = self.header.get("snapshot", {}).get("scn", 0)
        if type(scn) is not int or not 0 <= scn < 2**64:
            raise ArchiveDamaged("Damaged archive: invalid snapshot SCN")
        raw_migrations = self.header.get("migrations")
        if "migrations" in self.header:
            if not isinstance(raw_migrations, list) or len(raw_migrations) > MAX_TABLES:
                raise ArchiveDamaged("Damaged archive: invalid migrations in header")
            for item in raw_migrations:
                if not isinstance(item, dict):
                    raise ArchiveDamaged("Damaged archive: invalid migration entry in header")
                ver = item.get("version")
                name = item.get("name")
                csum = item.get("checksum")
                if (
                    not isinstance(ver, int)
                    or isinstance(ver, bool)
                    or not isinstance(name, str)
                    or not isinstance(csum, str)
                ):
                    raise ArchiveDamaged("Damaged archive: invalid migration entry in header")
        raw_sets = self.header.get("embedding_sets")
        if "embedding_sets" in self.header:
            if not isinstance(raw_sets, list) or len(raw_sets) > MAX_TABLES:
                raise ArchiveDamaged("Damaged archive: invalid embedding_sets in header")
            names: set[str] = set()
            for entry in raw_sets:
                if not isinstance(entry, dict) or any(
                    not isinstance(entry.get(key), str) or not entry[key]
                    for key in ("id", "provider", "model", "table_name")
                ):
                    raise ArchiveDamaged("Damaged archive: invalid embedding set")
                name = entry["table_name"]
                if (
                    not _IDENT_RE.fullmatch(name)
                    or name in names
                    or type(entry.get("dims")) is not int
                    or not 1 <= entry["dims"] <= 65535
                    or type(entry.get("active")) is not bool
                    or ("params" in entry and not isinstance(entry["params"], dict))
                ):
                    raise ArchiveDamaged("Damaged archive: invalid embedding set")
                names.add(name)

    # -- byte level ------------------------------------------------------------------------
    def _read_raw(self, size: int) -> bytes:
        data = self._file.read(size)
        self.bytes_read += len(data)
        return data

    def _decompressed(self) -> Iterator[bytes]:
        try:
            if self._dec is None:
                yield from self._plain()
            else:
                yield from self._decrypted()
        except zlib.error as exc:
            raise ArchiveDamaged(f"Damaged archive: compressed data is corrupt ({exc})") from exc

    def _inflate(self, data: bytes) -> Iterator[bytes]:
        while data:
            out = self._zlib.decompress(data, PIECE)
            if out:
                yield out
            if self._zlib.eof:
                return
            data = self._zlib.unconsumed_tail

    def _plain(self) -> Iterator[bytes]:
        while True:
            raw = self._read_raw(RAW_CHUNK)
            if not raw:
                raise ArchiveTruncated(
                    "Truncated archive: the file ends before the archive does "
                    "(an interrupted copy or download?)"
                )
            yield from self._inflate(raw)
            if self._zlib.eof:
                unused = self._zlib.unused_data
                self._sha.update(raw[: len(raw) - len(unused)])
                trailer = unused + self._read_raw(64)
                if len(trailer) < 32:
                    raise ArchiveTruncated("Truncated archive: the file checksum is missing")
                if len(trailer) > 32:
                    raise ArchiveDamaged("Damaged archive: unexpected bytes after the archive")
                if trailer != self._sha.digest():
                    raise ArchiveDamaged("Damaged archive: the file checksum does not match")
                return
            self._sha.update(raw)

    def _decrypted(self) -> Iterator[bytes]:
        assert self._dec is not None
        while True:
            raw = self._read_raw(RAW_CHUNK)
            plain = self._dec.update(raw) if raw else self._dec.finish()
            if plain:
                if self._zlib.eof:
                    raise ArchiveDamaged("Damaged archive: data follows the compressed stream")
                yield from self._inflate(plain)
            if not raw:
                if not self._zlib.eof:
                    raise ArchiveDamaged("Damaged archive: the compressed stream is incomplete")
                return

    def _need(self, size: int) -> None:
        if self._pos > 0 and (self._pos >= len(self._buf) or self._pos >= 65536):
            del self._buf[: self._pos]
            self._pos = 0
        while len(self._buf) - self._pos < size:
            try:
                piece = next(self._pieces)
            except StopIteration:
                raise ArchiveTruncated(
                    "Truncated archive: the file ends in the middle of a record"
                ) from None
            self.inflated_bytes += len(piece)
            if self.inflated_bytes > self._max_inflated_bytes:
                raise ArchiveDamaged(
                    "Damaged archive: uncompressed data exceeds maximum archive size"
                )
            if self._pos > 0:
                del self._buf[: self._pos]
                self._pos = 0
            self._buf += piece

    def _next_record(self) -> tuple[bytes, bytes]:
        if self._ended:
            raise ArchiveDamaged("Damaged archive: records after the trailer")
        self.records_read += 1
        if self.records_read > self._max_records:
            raise ArchiveDamaged("Damaged archive: archive exceeds maximum record count")
        self._need(1)
        kind = bytes(self._buf[self._pos : self._pos + 1])
        self._pos += 1
        length = shift = 0
        while True:
            self._need(1)
            byte = self._buf[self._pos]
            self._pos += 1
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
            if shift > 35:
                raise ArchiveDamaged("Damaged archive: invalid record length")
        limit = (
            min(self._max_record_bytes, MAX_METADATA_BYTES)
            if kind in b"HTEZ"
            else self._max_record_bytes
        )
        if length > limit:
            raise ArchiveDamaged("Damaged archive: record exceeds maximum size")
        self._need(length)
        payload = bytes(self._buf[self._pos : self._pos + length])
        self._pos += length
        if self._pos >= len(self._buf) or self._pos >= 65536:
            del self._buf[: self._pos]
            self._pos = 0
        return kind, payload

    @staticmethod
    def _json(payload: bytes) -> dict[str, Any]:
        def _reject_constant(val: str) -> Any:
            raise ArchiveDamaged(f"Damaged archive: invalid JSON constant {val}")

        # Bound nesting before json.loads allocates nested Python containers. Quoted
        # braces, escaped quotes and UTF-8 bytes do not affect structural depth.
        depth = 0
        quoted = escaped = False
        for byte in payload:
            if quoted:
                if escaped:
                    escaped = False
                elif byte == 92:
                    escaped = True
                elif byte == 34:
                    quoted = False
            elif byte == 34:
                quoted = True
            elif byte in (91, 123):
                depth += 1
                if depth > MAX_NESTING:
                    raise ArchiveDamaged("Damaged archive: metadata nesting exceeds limit")
            elif byte in (93, 125):
                depth -= 1
        try:
            value = json.loads(payload, parse_constant=_reject_constant)
        except ArchiveError:
            raise
        except (
            UnicodeDecodeError,
            ValueError,
            TypeError,
            RecursionError,
            ArithmeticError,
        ) as exc:
            raise ArchiveDamaged("Damaged archive: invalid metadata") from exc
        if not isinstance(value, dict):
            raise ArchiveDamaged("Damaged archive: invalid metadata")
        return value

    # -- structure -------------------------------------------------------------------------
    def _parse_table_infos(self) -> list[TableInfo]:
        raw_tables = self.header.get("tables")
        if not isinstance(raw_tables, list) or len(raw_tables) > MAX_TABLES:
            raise ArchiveDamaged("Damaged archive: invalid table list")
        infos: list[TableInfo] = []
        seen_tables: set[str] = set()
        for t in raw_tables:
            if not isinstance(t, dict):
                raise ArchiveDamaged("Damaged archive: invalid table entry")
            name = t.get("name")
            cols = t.get("columns")
            if not isinstance(name, str) or not _IDENT_RE.match(name):
                raise ArchiveDamaged("Damaged archive: invalid table name in header")
            if name in seen_tables:
                raise ArchiveDamaged(f"Damaged archive: duplicate table {name} in header")
            seen_tables.add(name)
            if not isinstance(cols, list) or not 1 <= len(cols) <= MAX_COLUMNS:
                raise ArchiveDamaged(f"Damaged archive: invalid column list for table {name}")
            seen_cols: set[str] = set()
            kinds: list[str] = []
            for c in cols:
                if not isinstance(c, dict):
                    raise ArchiveDamaged(f"Damaged archive: invalid column in table {name}")
                col_name = c.get("name")
                col_kind = c.get("kind")
                if not isinstance(col_name, str) or not _IDENT_RE.match(col_name):
                    raise ArchiveDamaged(f"Damaged archive: invalid column name in table {name}")
                if col_name in seen_cols:
                    raise ArchiveDamaged(
                        f"Damaged archive: duplicate column {name}.{col_name} in header"
                    )
                seen_cols.add(col_name)
                if not isinstance(col_kind, str) or col_kind not in KINDS:
                    raise ArchiveDamaged(
                        f"Damaged archive: invalid column kind for {name}.{col_name}"
                    )
                kinds.append(col_kind)
            infos.append(TableInfo(name, cols, kinds))
        return infos

    def table_infos(self) -> list[TableInfo]:
        return list(self._table_infos)

    def tables(self) -> Iterator[TableInfo]:
        for info in self.table_infos():
            kind, payload = self._next_record()
            if kind != b"T" or self._json(payload).get("table") != info.name:
                raise ArchiveDamaged(f"Damaged archive: expected the data of table {info.name}")
            self._table = info
            self._sum = TableSum()
            self._table_done = False
            yield info
            if not self._table_done:
                for _ in self.rows():
                    pass
        kind, payload = self._next_record()
        if kind != b"Z":
            raise ArchiveDamaged("Damaged archive: the trailer record is missing")
        trailer = self._json(payload)
        if trailer.get("tables") != self.summaries:
            raise ArchiveDamaged("Damaged archive: the trailer does not match the tables")
        self._ended = True
        # Drain to the end so the checksum / final segment is verified.
        if len(self._buf) - self._pos:
            raise ArchiveDamaged("Damaged archive: data follows the trailer")
        for piece in self._pieces:
            if piece:
                raise ArchiveDamaged("Damaged archive: data follows the trailer")
        self.trailer = trailer

    @property
    def summaries(self) -> dict[str, dict[str, Any]]:
        if not hasattr(self, "_summaries"):
            self._summaries: dict[str, dict[str, Any]] = {}
        return self._summaries

    def rows(self) -> Iterator[list[Any]]:
        info = self._table
        while True:
            self._skip_lobs()
            kind, payload = self._next_record()
            if kind == b"E":
                expected = self._json(payload)
                actual = {"table": info.name, **self._sum.summary()}
                if expected != actual:
                    raise ArchiveDamaged(
                        f"Damaged archive: the content of table {info.name} does not match "
                        "its checksum"
                    )
                self.summaries[info.name] = self._sum.summary()
                self._table_done = True
                return
            if kind != b"R":
                raise ArchiveDamaged(f"Damaged archive: unexpected record in table {info.name}")
            values = decode_row(info.kinds, payload)
            digest = RowDigest()
            for column_kind, value in zip(info.kinds, values, strict=True):
                if value is STREAMED:
                    digest.streamed()
                    self._lob_pending += 1
                else:
                    digest.value(column_kind, value)
            self._row_digest = digest
            self._lob_kinds = [k for k, v in zip(info.kinds, values, strict=True) if v is STREAMED]
            if not self._lob_pending:
                self._sum.add(digest.digest())
            yield values

    def lob(self) -> Iterator[bytes]:
        """Chunks of the row's next streamed large object."""
        if not self._lob_pending or self._row_digest is None:
            raise RuntimeError("No streamed value pending")
        digest = self._row_digest
        digest.lob_start()
        lob_bytes = 0
        decoder = (
            codecs.getincrementaldecoder("utf-8")() if self._lob_kinds.pop(0) == "clob" else None
        )
        while True:
            kind, payload = self._next_record()
            if kind == b"M":
                if payload:
                    raise ArchiveDamaged("Damaged archive: unexpected large-object terminator data")
                if decoder is not None:
                    try:
                        decoder.decode(b"", final=True)
                    except UnicodeDecodeError as exc:
                        raise ArchiveDamaged("Damaged archive: invalid UTF-8 large object") from exc
                break
            if kind != b"L":
                raise ArchiveDamaged("Damaged archive: a large object is cut short")
            lob_bytes += len(payload)
            if lob_bytes > self._max_lob_bytes:
                raise ArchiveDamaged("Damaged archive: large object exceeds maximum size")
            if decoder is not None:
                try:
                    decoder.decode(payload)
                except UnicodeDecodeError as exc:
                    raise ArchiveDamaged("Damaged archive: invalid UTF-8 large object") from exc
            digest.lob_part(payload)
            yield payload
        digest.lob_end()
        self._lob_pending -= 1
        if not self._lob_pending:
            self._sum.add(digest.digest())

    def _skip_lobs(self) -> None:
        while self._lob_pending:
            for _ in self.lob():
                pass


def is_lob(kind: str) -> bool:
    return kind in LOB_KINDS


def read_all(
    file: BinaryIO,
    passphrase: str | None = None,
    *,
    max_record_bytes: int = MAX_RECORD,
    max_lob_bytes: int = MAX_LOB_BYTES,
    max_records: int = MAX_RECORDS,
    max_inflated_bytes: int = MAX_INFLATED_BYTES,
) -> dict[str, Any]:
    """Verify an entire archive without a database and return its manifest."""
    reader = ArchiveReader(
        file,
        passphrase,
        max_record_bytes=max_record_bytes,
        max_lob_bytes=max_lob_bytes,
        max_records=max_records,
        max_inflated_bytes=max_inflated_bytes,
    )
    for _ in reader.tables():
        pass
    assert reader.trailer is not None
    return manifest(reader)


def manifest(reader: ArchiveReader) -> dict[str, Any]:
    trailer = reader.trailer or {}
    return {
        **reader.header,
        "encrypted": reader.encrypted,
        "contents": trailer.get("tables", {}),
        "finished_at": trailer.get("finished_at"),
        "file_bytes": reader.bytes_read,
        "inflated_bytes": reader.inflated_bytes,
        "records": reader.records_read,
    }


__all__ = ["ArchiveError", "ArchiveReader", "ArchiveWriter", "manifest", "read_all"]
