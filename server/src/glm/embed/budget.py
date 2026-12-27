"""Dependency-free E5 input sizing; estimates include two special-token slots.

This deliberately overestimates ordinary English/Traditional Chinese compared with
our measured model limits. It is a sizing heuristic, not a tokenizer or a guarantee
for adversarial strings/other languages. Count the complete prefix + heading + passage.
"""

import math
import re

from glm.dto import Vector

MAX_INPUT_TOKENS = 512


def estimate_tokens(text: str) -> int:
    """Estimate the full prefixed input with a 20% margin and two special-token slots.

    Calibrated on real E5 tail-influence measurements: ordinary Latin words cost at
    least one piece (one per seven letters), and contiguous Han text about one piece
    per two characters. Long identifiers/no-vowel strings use a denser fallback.
    Single/repeated Han characters, digits and punctuation cost one each; unsupported
    scripts/emoji use UTF-8 bytes. This is a heuristic, not an exact tokenizer: unusual
    vocabulary can need more pieces. The model still receives the complete input.
    """
    cost = 0.0
    for piece in re.findall(r"[A-Za-z]+|[\u3400-\u9fff]+|[^\s]", text):
        if piece.isascii() and piece.isalpha():
            if not re.search(r"[aeiouy]", piece, re.IGNORECASE):
                cost += len(piece)
            else:
                cost += max(1, len(piece) / (3 if len(piece) > 12 else 7))
        elif "\u3400" <= piece[0] <= "\u9fff":
            cost += max(1, len(piece) / 2)
            # Repetition often cannot exploit the normal two-character word pieces.
            cost += sum(len(m[0]) / 2 for m in re.finditer(r"(.)\1{2,}", piece))
        elif piece.isascii() or "\u3000" <= piece <= "\u303f" or "\uff00" <= piece <= "\uffef":
            cost += 1
        else:
            cost += len(piece.encode("utf-8"))
    return 2 + math.ceil(cost * 1.2)


class EmbeddingBatch(list[Vector]):
    """A list-compatible vector batch with per-input possible-truncation flags.

    A flag means the complete prefixed input exceeds the estimated model budget;
    Oracle's tokenizer may fit more than this conservative estimate. Flags belong to
    this result, so concurrent calls on one embedder cannot overwrite each other.
    """

    def __init__(self, vectors: list[Vector], truncation_flags: list[bool]) -> None:
        if len(vectors) != len(truncation_flags):
            raise ValueError("One truncation flag is required per embedding")
        super().__init__(vectors)
        self.truncation_flags = tuple(truncation_flags)
