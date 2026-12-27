"""Passphrase encryption: Argon2id keys and the STREAM construction over ChaCha20-Poly1305.

Layout after the 9-byte archive preamble (magic + flags with ENCRYPTED set)::

    params   1 version | 4 memory KiB | 4 iterations | 1 lanes | 16 salt | 7 nonce prefix
             | 4 segment size                                   (37 bytes, big-endian)
    check    HMAC-SHA256(check key, preamble + params)          (32) wrong passphrase
    sum      SHA-256(preamble + params + check)                 (32) damage in the header
    segments ChaCha20-Poly1305(segment key, nonce, plaintext, aad=SHA-256(preamble + params)),
             each holding
             ``segment size`` plaintext bytes except the last, which may be shorter (or empty)
    footer   b"GLMAEND\x01" + SHA-256 of all segments            (40) tells truncation from damage

The nonce is the 7-byte random prefix, a 4-byte big-endian segment counter and a final-segment
flag byte (the STREAM construction of Hoang, Reyhanitabar, Rogaway and Vizár, as used by age and
Tink), so segments cannot be reordered, dropped or truncated without detection, and no plaintext
is released before its segment authenticates. Keys come from HKDF-SHA256 over the Argon2id output.
All primitives come from the ``cryptography`` package.
"""

import hashlib
import hmac
import os
import struct
import threading
import unicodedata
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from glm.archive.errors import ArchiveDamaged, ArchiveTruncated, PassphraseTooShort, WrongPassphrase

VERSION = 1
SEGMENT = 64 * 1024
TAG = 16
PARAMS = struct.Struct(">BIIB16s7sI")
HEADER_SIZE = PARAMS.size + 32 + 32
MIN_PASSPHRASE = 8
MIN_MEMORY_KIB = 8 * 1024
MAX_MEMORY_KIB = 1024 * 1024
MIN_ITERATIONS = 1
MAX_ITERATIONS = 10
MIN_LANES = 1
MAX_LANES = 16
END = b"GLMAEND\x01"
FOOTER = len(END) + 32
_DERIVATIONS = threading.BoundedSemaphore(1)


@dataclass(frozen=True)
class KdfCost:
    memory_kib: int = 64 * 1024
    iterations: int = 3
    lanes: int = 4


def normalize(passphrase: str) -> bytes:
    """NFC so the same typed passphrase matches across input methods and systems."""
    value = unicodedata.normalize("NFC", passphrase)
    if len(value) < MIN_PASSPHRASE:
        raise PassphraseTooShort(f"Use a passphrase of at least {MIN_PASSPHRASE} characters")
    return value.encode("utf-8")


def _validate_cost(cost: KdfCost) -> None:
    if not (MIN_LANES <= cost.lanes <= MAX_LANES):
        raise ArchiveDamaged("Damaged archive: unsupported encryption parameters")
    if (
        not (MIN_MEMORY_KIB <= cost.memory_kib <= MAX_MEMORY_KIB)
        or cost.memory_kib < 8 * cost.lanes
        or not (MIN_ITERATIONS <= cost.iterations <= MAX_ITERATIONS)
    ):
        raise ArchiveDamaged("Damaged archive: unreasonable key-derivation cost")


def _keys(passphrase: str, salt: bytes, cost: KdfCost) -> tuple[bytes, bytes]:
    _validate_cost(cost)
    raw = normalize(passphrase)
    try:
        with _DERIVATIONS:
            master = Argon2id(
                salt=salt,
                length=32,
                iterations=cost.iterations,
                lanes=cost.lanes,
                memory_cost=cost.memory_kib,
            ).derive(raw)
    except ValueError as exc:
        raise ArchiveDamaged("Damaged archive: invalid key-derivation parameters") from exc

    def derive(info: bytes) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(master)

    return derive(b"google-lm archive v1 segments"), derive(b"google-lm archive v1 check")


def _nonce(prefix: bytes, counter: int, last: bool) -> bytes:
    if counter >= 1 << 32:
        raise ValueError("Archive too large for one encryption stream")
    return prefix + struct.pack(">I", counter) + (b"\x01" if last else b"\x00")


class Encryptor:
    """Push plaintext, pull ciphertext; never holds more than one segment."""

    def __init__(self, preamble: bytes, passphrase: str, cost: KdfCost | None = None) -> None:
        cost = cost or KdfCost()
        salt, prefix = os.urandom(16), os.urandom(7)
        segment_key, check_key = _keys(passphrase, salt, cost)
        params = PARAMS.pack(
            VERSION, cost.memory_kib, cost.iterations, cost.lanes, salt, prefix, SEGMENT
        )
        self.digest = hashlib.sha256(preamble + params).digest()
        check = hmac.new(check_key, preamble + params, hashlib.sha256).digest()
        self.header = params + check + hashlib.sha256(preamble + params + check).digest()
        self._aead = ChaCha20Poly1305(segment_key)
        self._prefix = prefix
        self._counter = 0
        self._pending = bytearray()
        self._sum = hashlib.sha256()

    def update(self, data: bytes) -> bytes:
        self._pending += data
        out = bytearray()
        # Keep at least one byte back: the last segment must be sealed with the final flag.
        while len(self._pending) > SEGMENT:
            chunk = bytes(self._pending[:SEGMENT])
            del self._pending[:SEGMENT]
            out += self._seal(chunk, last=False)
        return bytes(out)

    def finish(self) -> bytes:
        chunk = bytes(self._pending)
        self._pending.clear()
        return self._seal(chunk, last=True) + END + self._sum.digest()

    def _seal(self, chunk: bytes, *, last: bool) -> bytes:
        sealed = self._aead.encrypt(_nonce(self._prefix, self._counter, last), chunk, self.digest)
        self._counter += 1
        self._sum.update(sealed)
        return sealed


class Decryptor:
    """Push ciphertext, pull authenticated plaintext; call ``finish`` at end of input."""

    def __init__(self, preamble: bytes, header: bytes, passphrase: str) -> None:
        if len(header) != HEADER_SIZE:
            raise ArchiveTruncated("Truncated archive: the encryption header is incomplete")
        params, check, total = header[: PARAMS.size], header[PARAMS.size : -32], header[-32:]
        if hashlib.sha256(preamble + params + check).digest() != total:
            raise ArchiveDamaged(
                "Damaged archive: the encryption header does not match its checksum"
            )
        digest = hashlib.sha256(preamble + params).digest()
        version, memory, iterations, lanes, salt, prefix, segment = PARAMS.unpack(params)
        if version != VERSION or segment != SEGMENT:
            raise ArchiveDamaged("Damaged archive: unsupported encryption parameters")
        cost = KdfCost(memory, iterations, lanes)
        _validate_cost(cost)
        segment_key, check_key = _keys(passphrase, salt, cost)
        expected = hmac.new(check_key, preamble + params, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, check):
            raise WrongPassphrase(
                "Wrong passphrase: this archive was encrypted with a different passphrase"
            )
        self._aead = ChaCha20Poly1305(segment_key)
        self._digest = digest
        self._prefix = prefix
        self._counter = 0
        self._pending = bytearray()
        self._done = False
        self._sum = hashlib.sha256()

    def update(self, data: bytes) -> bytes:
        if self._done and data:
            raise ArchiveDamaged("Damaged archive: data follows the final encrypted segment")
        self._pending += data
        out = bytearray()
        # A full sealed segment followed by more bytes (beyond the footer) is never the last.
        while len(self._pending) > SEGMENT + TAG + FOOTER:
            chunk = bytes(self._pending[: SEGMENT + TAG])
            del self._pending[: SEGMENT + TAG]
            out += self._open(chunk, last=False)
        return bytes(out)

    def finish(self) -> bytes:
        if self._done:
            return b""
        data = bytes(self._pending)
        self._pending.clear()
        chunk, footer = data[:-FOOTER], data[-FOOTER:]
        if len(data) < TAG + FOOTER or footer[: len(END)] != END:
            raise ArchiveTruncated(
                "Truncated archive: the file ends before the archive does "
                "(an interrupted copy or download?)"
            )
        self._sum.update(chunk)
        if not hmac.compare_digest(self._sum.digest(), footer[len(END) :]):
            raise ArchiveDamaged("Damaged archive: the encrypted data does not match its checksum")
        try:
            plain = self._aead.decrypt(
                _nonce(self._prefix, self._counter, True), chunk, self._digest
            )
        except InvalidTag:
            try:
                self._aead.decrypt(_nonce(self._prefix, self._counter, False), chunk, self._digest)
            except InvalidTag:
                raise ArchiveDamaged(
                    f"Damaged archive: encrypted segment {self._counter} failed authentication"
                ) from None
            raise ArchiveDamaged(
                "Damaged archive: the final encrypted segment is missing"
            ) from None
        self._done = True
        return plain

    def _open(self, chunk: bytes, *, last: bool) -> bytes:
        try:
            plain = self._aead.decrypt(
                _nonce(self._prefix, self._counter, last), chunk, self._digest
            )
        except InvalidTag:
            raise ArchiveDamaged(
                f"Damaged archive: encrypted segment {self._counter} failed authentication"
            ) from None
        self._counter += 1
        self._sum.update(chunk)
        return plain
