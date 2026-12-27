#!/usr/bin/env python3
"""Verified, offline literal search of .glma snapshots; no database or model required."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO

from glm.archive import crypto
from glm.archive.codec import STREAMED
from glm.archive.container import ENCRYPTED, MAGIC, ArchiveReader
from glm.archive.errors import ArchiveDamaged, ArchiveError, ArchiveTooLarge, PassphraseRequired
from glm.archive.settings import ArchiveSettings
from glm.archive.verify import verify_stream

MIB = 1024 * 1024
MAX_SOURCES = 50_000
MAX_SOURCE_METADATA = 16 * MIB


@dataclass(frozen=True)
class Limits:
    archive_bytes: int = 512 * MIB
    inflated_bytes: int = 1024 * MIB
    document_bytes: int = 16 * MIB
    kdf_memory_kib: int = 64 * 1024

    def settings(self) -> ArchiveSettings:
        # Explicit reader bounds; never load the application's configuration files.
        return ArchiveSettings(
            max_record_bytes=16 * MIB,
            max_lob_bytes=self.inflated_bytes,
            max_records=2_000_000,
            max_inflated_bytes=self.inflated_bytes,
        )


@dataclass(frozen=True)
class Source:
    identity: str
    title: str
    provenance: str
    current_version: int | None
    eligible: bool


def _regular_file(path: Path) -> BinaryIO:
    # A FIFO/device must not block or become an unbounded input stream.
    descriptor = os.open(path.expanduser(), os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ArchiveError("A regular local file is required / 請使用本機一般檔案")
        result = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    return result


def _passphrase(raw: BinaryIO, secret_file: Path | None, limits: Limits) -> str | None:
    raw.seek(0)
    preamble = raw.read(len(MAGIC) + 1)
    encrypted = preamble[:-1] == MAGIC and bool(preamble[-1:] and preamble[-1] & ENCRYPTED)
    if encrypted:
        params = raw.read(crypto.PARAMS.size)
        if len(params) == crypto.PARAMS.size:
            memory_kib = crypto.PARAMS.unpack(params)[1]
            if memory_kib > limits.kdf_memory_kib:
                raise ArchiveTooLarge("Archive key derivation exceeds the memory budget")
    raw.seek(0)
    configured_file = secret_file or os.environ.get("GLM_ARCHIVE_PASSPHRASE_FILE")
    configured_secret = os.environ.get("GLM_ARCHIVE_PASSPHRASE")
    if configured_file:
        with _regular_file(Path(configured_file)) as secret:
            data = secret.readline(8193)
        if len(data) > 8192:
            raise ArchiveTooLarge("Passphrase file first line is too long")
        value = data.decode("utf-8").splitlines()[0] if data else ""
    elif configured_secret is not None:
        value = configured_secret
    elif encrypted:
        if not sys.stdin.isatty():
            raise PassphraseRequired("Use --passphrase-file / 請指定密碼檔案")
        value = getpass.getpass("Archive passphrase / 封存密碼: ")
    else:
        return None
    crypto.normalize(value)
    return value


def _reader(raw: BinaryIO, secret: str | None, limits: Limits) -> ArchiveReader:
    raw.seek(0)
    cfg = limits.settings()
    return ArchiveReader(
        raw,
        secret,
        max_record_bytes=cfg.max_record_bytes,
        max_lob_bytes=cfg.max_lob_bytes,
        max_records=cfg.max_records,
        max_inflated_bytes=cfg.max_inflated_bytes,
    )


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ArchiveDamaged("Invalid source version")
    number = int(value)
    if number != value or not 1 <= number < 10**10:
        raise ArchiveDamaged("Invalid source version")
    return number


def _sources(raw: BinaryIO, secret: str | None, limits: Limits) -> dict[str, Source]:
    result: dict[str, Source] = {}
    metadata_bytes = 0
    reader = _reader(raw, secret, limits)
    found = False
    for table in reader.tables():
        if table.name != "SOURCES":
            continue
        found = True
        names = [column["name"] for column in table.columns]
        required = {
            "ID",
            "TITLE",
            "PROVENANCE",
            "CURRENT_VERSION",
            "STATUS",
            "ENABLED",
            "DELETED_AT",
        }
        if not required.issubset(names):
            raise ArchiveDamaged("Archive lacks required source metadata")
        for values in reader.rows():
            row = dict(zip(names, values, strict=True))
            identity, title, provenance = row["ID"], row["TITLE"], row["PROVENANCE"]
            if (
                not isinstance(identity, str)
                or not 1 <= len(identity) <= 128
                or identity in result
                or title is not None
                and (not isinstance(title, str) or len(title) > 1000)
                or provenance not in ("original", "derived")
            ):
                raise ArchiveDamaged("Invalid source metadata")
            title = title or ""
            metadata_bytes += len(identity.encode()) + len(title.encode())
            if len(result) >= MAX_SOURCES or metadata_bytes > MAX_SOURCE_METADATA:
                raise ArchiveTooLarge("Source metadata exceeds the reader budget")
            version = None if row["CURRENT_VERSION"] is None else _integer(row["CURRENT_VERSION"])
            result[identity] = Source(
                identity,
                title,
                provenance,
                version,
                row["STATUS"] == "ready" and row["ENABLED"] == 1 and row["DELETED_AT"] is None,
            )
    if not found:
        raise ArchiveDamaged("Archive has no source table")
    return result


def _content(reader: ArchiveReader, values: list[Any], index: int, limit: int) -> str:
    content = values[index]
    # Consume earlier LOBs in order; do not retain raw files, settings or credentials.
    for value in values[:index]:
        if value is STREAMED:
            for _ in reader.lob():
                pass
    if content is STREAMED:
        data = bytearray()
        for piece in reader.lob():
            if len(data) + len(piece) > limit:
                raise ArchiveTooLarge("Source text exceeds --max-document-mib")
            data.extend(piece)
        return data.decode("utf-8")
    if content is None:
        return ""
    if not isinstance(content, str):
        raise ArchiveDamaged("Invalid source text")
    if len(content.encode("utf-8")) > limit:
        raise ArchiveTooLarge("Source text exceeds --max-document-mib")
    return content


def search_archive(
    path: Path,
    query: str,
    *,
    passphrase_file: Path | None = None,
    limit: int = 20,
    context: int = 80,
    include_derived: bool = False,
    all_versions: bool = False,
    case_sensitive: bool = False,
    limits: Limits | None = None,
) -> dict[str, Any]:
    """Return bounded matches only after every pass validates the complete archive."""
    if not query.strip() or len(query) > 256 or not 1 <= limit <= 200 or not 0 <= context <= 500:
        raise ValueError("Invalid query or result bounds")
    limits = limits or Limits()
    pattern = re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    matches: list[dict[str, Any]] = []
    total = 0
    with _regular_file(path) as raw:
        before = os.fstat(raw.fileno())
        if before.st_size > limits.archive_bytes:
            raise ArchiveTooLarge("Archive exceeds --max-archive-mib")
        secret = _passphrase(raw, passphrase_file, limits)
        verify_stream(raw, secret, settings=limits.settings())
        sources = _sources(raw, secret, limits)
        reader = _reader(raw, secret, limits)
        found = False
        for table in reader.tables():
            if table.name != "SOURCE_VERSIONS":
                continue
            found = True
            names = [column["name"] for column in table.columns]
            if not {"SOURCE_ID", "VERSION", "TEXT_CONTENT"}.issubset(names):
                raise ArchiveDamaged("Archive lacks versioned source text")
            for values in reader.rows():
                source_id = values[names.index("SOURCE_ID")]
                if not isinstance(source_id, str) or source_id not in sources:
                    raise ArchiveDamaged("Version refers to an unknown source")
                source = sources[source_id]
                version = _integer(values[names.index("VERSION")])
                if (
                    not source.eligible
                    or source.provenance == "derived"
                    and not include_derived
                    or not all_versions
                    and version != source.current_version
                ):
                    continue
                text = _content(reader, values, names.index("TEXT_CONTENT"), limits.document_bytes)
                for match in pattern.finditer(text):
                    total += 1
                    if len(matches) == limit:
                        continue
                    start, end = match.span()
                    snippet_start, snippet_end = (
                        max(0, start - context),
                        min(len(text), end + context),
                    )
                    matches.append(
                        {
                            "source_id": source.identity,
                            "title": source.title,
                            "version": version,
                            "provenance": source.provenance,
                            "independent_evidence": source.provenance == "original",
                            "char_start": start,
                            "char_end": end,
                            "quote": text[start:end],
                            "snippet_start": snippet_start,
                            "snippet_end": snippet_end,
                            "snippet": text[snippet_start:snippet_end],
                        }
                    )
        if not found:
            raise ArchiveDamaged("Archive has no versioned source table")
        after = os.fstat(raw.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ArchiveDamaged("Archive changed while being read")
    return {
        "verified": True,
        "mode": "offline_literal_search",
        "scope": "all_versions" if all_versions else "current_versions",
        "includes_derived": include_derived,
        "offset_unit": "unicode_code_points",
        "total_matches": total,
        "truncated": total > len(matches),
        "items": matches,
    }


def _bounded(low: int, high: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"Must be {low}–{high} / 範圍 {low}–{high}")
        return number

    return parse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Local .glma snapshot / 本機封存檔")
    parser.add_argument("query", help="Literal text (English or Chinese) / 中英文字串")
    parser.add_argument(
        "--passphrase-file", type=Path, help="Private file, first line / 私人密碼檔首行"
    )
    parser.add_argument("--limit", type=_bounded(1, 200), default=20)
    parser.add_argument(
        "--context", type=_bounded(0, 500), default=80, help="Snippet code points per side"
    )
    parser.add_argument(
        "--include-derived", action="store_true", help="Include clearly labelled derived text"
    )
    parser.add_argument("--all-versions", action="store_true", help="Include historical versions")
    parser.add_argument("--case-sensitive", action="store_true")
    parser.add_argument("--max-archive-mib", type=_bounded(1, 8192), default=512)
    parser.add_argument("--max-inflated-mib", type=_bounded(1, 8192), default=1024)
    parser.add_argument("--max-document-mib", type=_bounded(1, 64), default=16)
    parser.add_argument("--max-kdf-mib", type=_bounded(8, 1024), default=64)
    args = parser.parse_args(argv)
    try:
        result = search_archive(
            args.archive,
            args.query,
            passphrase_file=args.passphrase_file,
            limit=args.limit,
            context=args.context,
            include_derived=args.include_derived,
            all_versions=args.all_versions,
            case_sensitive=args.case_sensitive,
            limits=Limits(
                args.max_archive_mib * MIB,
                args.max_inflated_mib * MIB,
                args.max_document_mib * MIB,
                args.max_kdf_mib * 1024,
            ),
        )
    except ArchiveError as exc:
        # Archive metadata, filesystem paths and secret values never enter diagnostics.
        print(
            f"{exc.code}: Cannot read this archive / 無法讀取封存檔；請檢查檔案、密碼與限制",
            file=sys.stderr,
        )
        return exc.exit_code
    except (OSError, UnicodeError, ValueError):
        print("reader_error: Check local files and query / 請檢查本機檔案與查詢", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
