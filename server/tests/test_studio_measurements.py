"""Opt-in local encoding measurements; no model or speech service is used."""

import io
import json
import shutil
import time
import tracemalloc
import wave
from pathlib import Path

import pytest

from glm.studio import audio
from glm.studio.speech import Audio

pytestmark = pytest.mark.measure


@pytest.mark.parametrize("minutes", [5, 30])
def test_streamed_audio_assembly_memory(tmp_path: Path, minutes: int) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for the local encoding measurement")
    # Reuse one 20-second PCM segment: measure assembly allocations, not input construction.
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, audio.RATE, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(audio.RATE * 2 * 20))
    segment = Audio(output.getvalue(), "audio/wav")
    count = minutes * 3
    segments = [
        (segment, {"turn": str(i), "chapter": i // 15, "chapter_title": "研究 😀𠮷"})
        for i in range(count)
    ]
    tracemalloc.start()
    try:
        started = time.perf_counter()
        result, info = audio.assemble(segments, ffmpeg, tmp_path)
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(
        "STUDIO_ASSEMBLY_MEASUREMENT",
        json.dumps(
            {
                "minutes": minutes,
                "seconds": elapsed,
                "python_peak_bytes": peak,
                "encoded_bytes": len(result.data),
                "mib_per_minute": len(result.data) / 1048576 / (info["duration"] / 60),
            }
        ),
        flush=True,
    )
    assert result.media_type == "audio/mpeg"
    assert info["duration"] == pytest.approx(minutes * 60 + (count - 1) * audio.GAP)
    # Holding the complete PCM recording would violate this size-derived bound.
    assert peak < minutes * 60 * audio.RATE * 2 / 2
    assert not list(tmp_path.iterdir())
