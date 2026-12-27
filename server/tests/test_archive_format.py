"""Archive container and encryption, without a database."""

import array
import io
import os
from decimal import Decimal
from pathlib import Path

import pytest

from glm.archive.codec import STREAMED
from glm.archive.container import ArchiveReader, ArchiveWriter, read_all
from glm.archive.crypto import KdfCost
from glm.archive.errors import (
    ArchiveDamaged,
    ArchiveTruncated,
    PassphraseRequired,
    PassphraseTooShort,
    UnsupportedArchive,
    WrongPassphrase,
)

CHEAP = KdfCost(memory_kib=8 * 1024, iterations=1, lanes=1)
KINDS = ["text", "number", "clob", "blob", "json", "vector", "timestamp_tz", "raw", "boolean"]
SECRET = "臺灣 secret passphrase 😀"


def build(passphrase: str | None = None, big: bytes = b"") -> bytes:
    writer = ArchiveWriter(passphrase, CHEAP)
    out = bytearray()
    writer.header(
        {
            "format": "google-lm-notebook-archive",
            "format_version": 1,
            "notebook": {"title": "臺灣研究筆記"},
            "tables": [
                {"name": "T", "columns": [{"name": k.upper(), "kind": k} for k in KINDS]},
                {"name": "EMPTY", "columns": [{"name": "A", "kind": "text"}]},
            ],
        }
    )
    writer.begin_table("T", KINDS)
    writer.row(
        [
            "passage 𠮷😀",
            Decimal("3.14159265358979323846264338327950288"),
            "長文 𠮷" * 10,
            b"\x00\x01",
            '{"b":1,"a":[1.1,null]}',
            array.array("f", [0.1, -2.5, 3.0]),
            "2026-03-08T01:59:59.123456000 AMERICA/NEW_YORK EST",
            b"\xff",
            True,
        ]
    )
    writer.row([None, None, "", b"", "null", None, None, None, False])
    writer.row(["streamed", Decimal(1), STREAMED, STREAMED, None, None, None, None, None])
    writer.lob_chunk("前半".encode())
    writer.lob_chunk("後半 𠮷".encode())
    writer.lob_end()
    for start in range(0, len(big), 65536):
        writer.lob_chunk(big[start : start + 65536])
    writer.lob_end()
    writer.end_table()
    writer.begin_table("EMPTY", ["text"])
    writer.end_table()
    writer.finish({"finished_at": "2026-11-10T00:00:00Z"})
    out += writer.take()
    return bytes(out)


def test_round_trip_and_values() -> None:
    data = build(big=bytes(range(256)) * 1000)
    reader = ArchiveReader(io.BytesIO(data))
    assert reader.header["notebook"]["title"] == "臺灣研究筆記"
    seen = []
    for table in reader.tables():
        for row in reader.rows():
            if table.name == "T" and row[2] is STREAMED:
                text = b"".join(reader.lob()).decode()
                blob = b"".join(reader.lob())
                row = [row[0], text, len(blob)]
            seen.append(row)
    assert seen[0][1] == Decimal("3.14159265358979323846264338327950288")
    assert seen[0][5].tobytes() == array.array("f", [0.1, -2.5, 3.0]).tobytes()
    assert seen[1][2] == "" and seen[1][3] == b"" and seen[1][4] == "null"
    assert seen[2] == ["streamed", "前半後半 𠮷", 256000]
    assert reader.trailer and reader.trailer["tables"]["T"]["rows"] == 3


def test_skipping_lobs_still_verifies() -> None:
    manifest = read_all(io.BytesIO(build(big=b"x" * 300_000)))
    assert manifest["contents"]["T"]["rows"] == 3
    assert manifest["contents"]["EMPTY"]["rows"] == 0


@pytest.mark.parametrize("position", [12, 40, 200, -40, -5])
def test_flipped_byte_is_damage(position: int) -> None:
    data = bytearray(build(big=b"y" * 5000))
    data[position] ^= 0x01
    with pytest.raises(ArchiveDamaged):
        read_all(io.BytesIO(bytes(data)))


def test_truncation_is_reported() -> None:
    data = build(big=b"z" * 5000)
    for cut in (len(data) - 1, len(data) - 33, len(data) // 2, 20):
        with pytest.raises(ArchiveTruncated):
            read_all(io.BytesIO(data[:cut]))


def test_not_an_archive() -> None:
    with pytest.raises(UnsupportedArchive):
        read_all(io.BytesIO(b"PK\x03\x04 a zip file"))


def test_encryption_errors_are_distinct(tmp_path: Path) -> None:
    data = build(SECRET, big=os.urandom(200_000))
    assert "臺灣".encode() not in data and b"passage" not in data
    assert read_all(io.BytesIO(data), SECRET)["notebook"]["title"] == "臺灣研究筆記"
    with pytest.raises(PassphraseRequired):
        read_all(io.BytesIO(data))
    with pytest.raises(WrongPassphrase):
        read_all(io.BytesIO(data), "another passphrase")
    for cut in (len(data) - 1, len(data) - 70_000, 9 + 101 + 10):
        with pytest.raises(ArchiveTruncated):
            read_all(io.BytesIO(data[:cut]), SECRET)
    for position in (15, 9 + 50, 9 + 101 + 3, len(data) // 2, len(data) - 3):
        flipped = bytearray(data)
        flipped[position] ^= 0x80
        with pytest.raises(ArchiveDamaged):
            read_all(io.BytesIO(bytes(flipped)), SECRET)
    with pytest.raises(PassphraseTooShort):
        build("short")


def test_segment_boundaries() -> None:
    # Plaintext lengths around the 64 KiB segment size, including an exact multiple.
    for size in (0, 1, 65535, 65536, 65537, 131072):
        writer = ArchiveWriter(SECRET, CHEAP)
        writer.header(
            {
                "format": "google-lm-notebook-archive",
                "format_version": 1,
                "tables": [{"name": "B", "columns": [{"name": "B", "kind": "blob"}]}],
            }
        )
        writer.begin_table("B", ["blob"])
        writer.row([STREAMED])
        writer.lob_chunk(bytes(size))
        writer.lob_end()
        writer.end_table()
        writer.finish({})
        assert read_all(io.BytesIO(writer.take()), SECRET)["contents"]["B"]["rows"] == 1


def test_empty_passphrase_and_passphrase_on_plain_archive() -> None:
    with pytest.raises(PassphraseTooShort):
        build("")
    plain = build()
    with pytest.raises(Exception) as exc:
        read_all(io.BytesIO(plain), SECRET)
    assert getattr(exc.value, "code", None) == "archive_not_encrypted"


def test_kdf_parameter_bounds_and_invalid_values() -> None:
    import hashlib

    from pydantic import ValidationError

    from glm.archive import crypto
    from glm.archive.container import ENCRYPTED, MAGIC
    from glm.archive.settings import ArchiveSettings

    preamble = MAGIC + bytes((ENCRYPTED,))

    def craft_kdf_header(memory_kib: int, iterations: int, lanes: int) -> bytes:
        params = crypto.PARAMS.pack(
            crypto.VERSION,
            memory_kib,
            iterations,
            lanes,
            os.urandom(16),
            os.urandom(7),
            crypto.SEGMENT,
        )
        check = os.urandom(32)
        return preamble + params + check + hashlib.sha256(preamble + params + check).digest()

    # Out-of-range KDF parameters in file header must raise ArchiveDamaged, never ValueError
    for bad_mem, bad_iter, bad_lanes in (
        (0, 3, 4),
        (65536, 0, 4),
        (64, 1, 64),
        (8, 1, 1),  # below floor 8192 KiB
        (8191, 1, 1),
        (1024 * 1024 + 1, 1, 1),  # over 1 GiB cap
        (1536 * 1024, 1, 1),
        (65536, 11, 1),  # over 10 iterations cap
        (384 * 1024, 12, 1),
        (65536, 3, 17),  # over 16 lanes cap
        (65536, 3, 32),
        (65536, 3, 0),
    ):
        with pytest.raises(ArchiveDamaged):
            ArchiveReader(io.BytesIO(craft_kdf_header(bad_mem, bad_iter, bad_lanes)), SECRET)

    # Write-side settings must enforce the same bounds
    with pytest.raises(ValidationError):
        ArchiveSettings(kdf_memory_kib=1024 * 1024 + 1)
    with pytest.raises(ValidationError):
        ArchiveSettings(kdf_memory_kib=4096)
    with pytest.raises(ValidationError):
        ArchiveSettings(kdf_iterations=11)
    with pytest.raises(ValidationError):
        ArchiveSettings(kdf_lanes=17)


def test_crafted_malformed_records_and_headers_raise_archive_error(tmp_path: Path) -> None:

    from glm.archive import codec
    from glm.archive.codec import varint
    from glm.archive.container import FORMAT, FORMAT_VERSION, dumps
    from glm.archive.errors import ArchiveError
    from glm.archive.restore import _archive_summary, compatible, verify_file
    from glm.db import migrations

    mig = [
        {"version": m.version, "name": m.name, "checksum": m.checksum}
        for m in migrations.discover()
    ]

    def base(tables: object, **extra: object) -> dict:
        h: dict = {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "created_at": "2026-11-10T00:00:00Z",
            "software": {"name": "google-lm", "version": "x"},
            "notebook": {"id": "N", "title": "t"},
            "snapshot": {"scn": 1, "at": "x"},
            "migrations": mig,
            "schema_version": 90,
            "embedding_sets": [],
            "without_credentials": False,
            "tables": tables,
        }
        h.update(extra)
        return h

    def sized(tag: int, payload: bytes) -> bytes:
        return bytes((tag,)) + varint(len(payload)) + payload

    def raw_bytes(header: dict, records: list[tuple[bytes, bytes]]) -> bytes:
        w = ArchiveWriter()
        w.header(header)
        for kind, payload in records:
            w._record(kind, payload)
        w._emit(w._zlib.flush())
        w._out += w._sha.digest()
        return w.take()

    def row_blob(col_kind: str, row_payload: bytes) -> bytes:
        return raw_bytes(
            base([{"name": "A", "columns": [{"name": "C", "kind": col_kind}]}]),
            [(b"T", dumps({"table": "A"})), (b"R", row_payload)],
        )

    malformed_blobs = [
        row_blob("vector", bytes((codec.VECTOR,))),
        row_blob("vector", bytes((codec.VECTOR,)) + b"f\x04\x10\x00\x00"),
        row_blob("text", sized(codec.BYTES, b"abc")),
        row_blob("raw", sized(codec.TEXT, b"abc")),
        row_blob("text", bytes((codec.TRUE,))),
        row_blob("number", sized(codec.TEXT, "１２".encode())),
        row_blob("weird", sized(codec.TEXT, b"abc")),
        row_blob("json", sized(codec.JSON, b"{nope")),
        row_blob("json", sized(codec.JSON, b"[" * 100000 + b"]" * 100000)),
        row_blob("json", sized(codec.JSON, b"NaN")),
        row_blob("json", bytes((codec.DOUBLE,)) + b"\0" * 8),
        raw_bytes(
            base([{"name": ["A"], "columns": []}]),
            [
                (b"T", dumps({"table": ["A"]})),
                (b"E", dumps({"table": ["A"], "rows": 0, "checksum": "0" * 64})),
            ],
        ),
        raw_bytes(base("abc"), []),
        raw_bytes(base([{"name": "A", "columns": [{"name": "C"}]}]), []),
        raw_bytes(base([], notebook="abc"), [(b"Z", dumps({"tables": {}, "finished_at": "x"}))]),
        raw_bytes(base([], migrations="abc"), [(b"Z", dumps({"tables": {}, "finished_at": "x"}))]),
        raw_bytes(
            base([], migrations=[{"version": 999}]),
            [(b"Z", dumps({"tables": {}, "finished_at": "x"}))],
        ),
        raw_bytes(
            base([], migrations=[{"version": "x", "name": "n", "checksum": "c"}]),
            [(b"Z", dumps({"tables": {}, "finished_at": "x"}))],
        ),
    ]

    for idx, blob in enumerate(malformed_blobs):
        p = tmp_path / f"malformed-{idx}.glma"
        p.write_bytes(blob)
        with pytest.raises(ArchiveError):
            m = verify_file(p)
            compatible(m)
            _archive_summary(m, p)


def test_fuzz_bit_flips_and_truncations_always_raise_archive_error() -> None:
    import json
    import random

    from glm.archive.container import FORMAT, FORMAT_VERSION
    from glm.archive.errors import ArchiveError

    rng = random.Random(20261110)

    # Exhaustive single-bit flips and truncations on a small archive with all 10 column kinds.
    all_kinds = [
        "text",
        "raw",
        "number",
        "double",
        "boolean",
        "json",
        "timestamp",
        "timestamp_tz",
        "clob",
        "blob",
        "vector",
    ]
    for passphrase in (None, "秘密密語-fuzz"):
        sw = ArchiveWriter(
            passphrase=passphrase,
            cost=KdfCost(memory_kib=8192, iterations=1, lanes=1) if passphrase else None,
        )
        sw.header(
            {
                "format": FORMAT,
                "format_version": FORMAT_VERSION,
                "migrations": [],
                "tables": [
                    {
                        "name": "A",
                        "columns": [{"name": f"C{i}", "kind": k} for i, k in enumerate(all_kinds)],
                    }
                ],
            }
        )
        sw.begin_table("A", all_kinds)
        sw.row(
            [
                "臺灣😀",
                b"\x00\xff",
                Decimal("12.34"),
                1.25,
                True,
                '{"a":1}',
                "2026-11-10 00:00:00.000000",
                "2026-11-10 00:00:00.000000 +00:00",
                STREAMED,
                STREAMED,
                array.array("f", [1.0, -2.0]),
            ]
        )
        sw.lob_chunk("串流文字".encode())
        sw.lob_end()
        sw.lob_chunk(b"\xde\xad\xbe\xef")
        sw.lob_end()
        sw.end_table()
        sw.finish({})
        small_blob = sw.take()
        assert read_all(io.BytesIO(small_blob), passphrase)["contents"]["A"]["rows"] == 1
        for cut in range(len(small_blob)):
            with pytest.raises(ArchiveError):
                read_all(io.BytesIO(small_blob[:cut]), passphrase)
        for pos in range(len(small_blob)):
            for bit in range(8):
                mut = bytearray(small_blob)
                mut[pos] ^= 1 << bit
                with pytest.raises(ArchiveError):
                    read_all(io.BytesIO(bytes(mut)), passphrase)
        print(
            "FUZZ_SMALL",
            {
                "encrypted": passphrase is not None,
                "bytes": len(small_blob),
                "truncations": len(small_blob),
                "bit_flips": 8 * len(small_blob),
            },
            flush=True,
        )

    kinds = ["text", "raw", "number", "json", "vector", "boolean", "text"]
    w = ArchiveWriter()
    w.header(
        {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "migrations": [],
            "tables": [
                {
                    "name": "A",
                    "columns": [{"name": f"C{i}", "kind": k} for i, k in enumerate(kinds)],
                }
            ],
        }
    )
    w.begin_table("A", kinds)
    for i in range(600):
        w.row(
            [
                rng.randbytes(6).hex(),
                rng.randbytes(40),
                Decimal(rng.randrange(10**9)),
                json.dumps({"k": rng.randbytes(4).hex()}),
                array.array("f", [rng.random() for _ in range(8)]),
                bool(i & 1),
                None if i % 5 == 0 else rng.randbytes(3).hex(),
            ]
        )
    w.end_table()
    w.finish({})
    blob = w.take()
    assert read_all(io.BytesIO(blob))["contents"]["A"]["rows"] == 600

    for _ in range(4000):
        mutated = bytearray(blob)
        pos = rng.randrange(len(mutated))
        mutated[pos] ^= 1 << rng.randrange(8)
        with pytest.raises(ArchiveError):
            read_all(io.BytesIO(bytes(mutated)))
    print("FUZZ_LARGE", {"bytes": len(blob), "bit_flips": 4000, "seed": 20261110}, flush=True)


def test_size_bounds_record_lob_records_inflated(tmp_path: Path) -> None:
    import threading
    import time
    import tracemalloc

    from glm.archive.container import FORMAT, FORMAT_VERSION
    from glm.archive.restore import verify_file
    from glm.archive.settings import ArchiveSettings

    # 1. A 63 KiB archive whose H or R record inflates to 63 MiB is rejected immediately
    # before allocating 63 MiB (peak heap < 10 MiB).
    w = ArchiveWriter()
    w.header(
        {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "migrations": [],
            "tables": [{"name": "A", "columns": [{"name": "C", "kind": "text"}]}],
        }
    )
    w.begin_table("A", ["text"])
    w.row(["a" * (63 * 1024 * 1024)])
    w.end_table()
    w.finish({})
    bomb = tmp_path / "bomb.glma"
    bomb.write_bytes(w.take())
    assert bomb.stat().st_size < 100 * 1024

    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        with pytest.raises(ArchiveDamaged, match="record exceeds maximum size"):
            verify_file(bomb)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 10 * 1024 * 1024, f"Decompression bomb allocated {peak / 2**20:.1f} MiB"

    # 2. Configurable bounds: max_lob_bytes, max_records, max_inflated_bytes
    lob_archive = tmp_path / "lob.glma"
    lob_archive.write_bytes(build(big=b"x" * 200_000))
    with pytest.raises(ArchiveDamaged, match="large object exceeds maximum size"):
        verify_file(
            lob_archive,
            settings=ArchiveSettings(max_lob_bytes=1024 * 1024).model_copy(
                update={"max_lob_bytes": 100_000}
            ),
        )
    with pytest.raises(ArchiveDamaged, match="exceeds maximum record count"):
        verify_file(
            lob_archive,
            settings=ArchiveSettings().model_copy(update={"max_records": 5}),
        )
    with pytest.raises(ArchiveDamaged, match="exceeds maximum archive size"):
        verify_file(
            lob_archive,
            settings=ArchiveSettings().model_copy(update={"max_inflated_bytes": 50_000}),
        )

    # 3. Process-wide single verification lock: concurrent verify_file calls do not overlap
    active = 0
    max_active = 0
    lock = threading.Lock()

    def on_bytes(_done: int) -> None:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1

    threads = [
        threading.Thread(target=verify_file, args=(lob_archive, None, on_bytes)) for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max_active == 1
