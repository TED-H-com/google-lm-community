"""Ephemeral audio decoding/assembly; PCM timestamps are the authority for chapters."""

import io
import re
import shutil
import subprocess
import tempfile
import wave
from collections.abc import Sequence
from pathlib import Path

from glm.studio.speech import Audio

RATE = 24000
GAP = 0.18
MP3_BITRATE = "32k"

_ABBREVS = {
    "dr",
    "mr",
    "mrs",
    "ms",
    "prof",
    "sr",
    "jr",
    "st",
    "vs",
    "etc",
    "fig",
    "no",
    "vol",
    "inc",
    "ltd",
    "co",
    "corp",
    "al",
    "cf",
    "eg",
    "ie",
    "e.g",
    "i.e",
    "u.s",
    "u.k",
    "e.u",
    "ph.d",
}


def _sentence_spans(text: str) -> list[str]:
    spans: list[str] = []
    n = len(text)
    start = 0
    i = 0
    while i < n:
        ch = text[i]
        if ch in "。！？；":
            i += 1
            while i < n and text[i] in "。！？；」』）》”’\"')\\]":
                i += 1
            while i < n and text[i].isspace():
                i += 1
            spans.append(text[start:i])
            start = i
            continue
        if ch in ".!?;":
            is_boundary = False
            if ch == ".":
                # Never split inside an ellipsis (...) or when not followed by whitespace.
                next_dot = i + 1 < n and text[i + 1] == "."
                if not next_dot and (i + 1 == n or text[i + 1].isspace()):
                    before = text[start:i].rstrip(".")
                    m = re.search(r"([A-Za-z0-9.]+)$", before)
                    token = m.group(1) if m else ""
                    lower = token.lower().rstrip(".")
                    is_abbrev = (
                        lower in _ABBREVS or "." in lower or (len(lower) == 1 and lower.isalpha())
                    )
                    if not is_abbrev:
                        j = i + 1
                        while j < n and text[j] in "\"'”’)\\]":
                            j += 1
                        while j < n and text[j].isspace():
                            j += 1
                        if j == n or bool(re.match(r"[A-Z\u3400-\u9fff\"“'‘「『(\[]", text[j])):
                            is_boundary = True
            else:
                # ! ? ; must be at end or followed by whitespace (not inside a URL query/entity).
                if i + 1 == n or text[i + 1].isspace():
                    is_boundary = True
            if is_boundary:
                i += 1
                while i < n and text[i] in "\"'”’)\\]":
                    i += 1
                while i < n and text[i].isspace():
                    i += 1
                spans.append(text[start:i])
                start = i
                continue
        i += 1
    if start < n:
        spans.append(text[start:])
    return [s for s in spans if s.strip()]


def split_turn(text: str, limit: int = 500) -> list[str]:
    pieces: list[str] = []
    current = ""
    for span in _sentence_spans(text):
        stripped = span.strip()
        if not stripped:
            continue
        candidate = (current + span) if current else span
        if current and len(candidate.strip()) > limit:
            pieces.append(current.strip())
            current = ""
        if len(stripped) > limit:
            if current:
                pieces.append(current.strip())
                current = ""
            sentence = stripped
            while len(sentence) > limit:
                # Fallback for sentences longer than a provider's limit, at a word boundary.
                stop = sentence.rfind(" ", 0, limit + 1)
                stop = stop if stop > limit // 2 else limit
                pieces.append(sentence[:stop].strip())
                sentence = sentence[stop:].lstrip()
            current = sentence
        else:
            current = (current + span) if current else span
    if current.strip():
        pieces.append(current.strip())
    return pieces


def command(args: list[str]) -> None:
    result = subprocess.run(args, capture_output=True, timeout=180, check=False)
    if result.returncode:
        raise ValueError("ffmpeg could not decode or assemble speech audio")


def pcm(audio_or_path: Audio | Path, ffmpeg: str, directory: Path) -> bytes:
    try:
        raw_source: str | io.BytesIO = (
            str(audio_or_path)
            if isinstance(audio_or_path, Path)
            else io.BytesIO(audio_or_path.data)
        )
        with wave.open(raw_source, "rb") as stream:
            if (
                stream.getnchannels() == 1
                and stream.getsampwidth() == 2
                and stream.getframerate() == RATE
            ):
                return stream.readframes(stream.getnframes())
    except (wave.Error, EOFError):
        pass
    binary = shutil.which(ffmpeg) if ffmpeg else None
    if not binary:
        raise ValueError(
            "Without ffmpeg, speech must return 24 kHz mono 16-bit PCM WAV; "
            "use fake or a WAV-capable endpoint"
        )
    if isinstance(audio_or_path, Path):
        source = audio_or_path
    else:
        source = directory / "input.audio"
        source.write_bytes(audio_or_path.data)
    target = directory / "decoded.wav"
    command(
        [
            binary,
            "-y",
            "-v",
            "error",
            "-i",
            str(source),
            "-ar",
            str(RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(target),
        ]
    )
    with wave.open(str(target), "rb") as stream:
        return stream.readframes(stream.getnframes())


def encode_wav(frames: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        stream.writeframes(frames)
    return out.getvalue()


def normalize_segment(audio: Audio, ffmpeg: str, spool: Path) -> Audio:
    spool.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="studio-", dir=spool) as tmp:
        return Audio(encode_wav(pcm(audio, ffmpeg, Path(tmp))), "audio/wav")


def assemble(
    segments: Sequence[tuple[Audio | Path, dict]], ffmpeg: str, spool: Path
) -> tuple[Audio, dict]:
    spool.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="studio-", dir=spool) as tmp:
        directory = Path(tmp)
        source = directory / "joined.wav"
        gap_bytes = bytes(round(GAP * RATE) * 2)
        byte_count = 0
        transcript = []
        chapters = []
        with wave.open(str(source), "wb") as wav_out:
            wav_out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            for index, (item, meta) in enumerate(segments):
                data = pcm(item, ffmpeg, directory)
                # Gap at turn boundaries; split sentences in the same turn join directly.
                if index and meta["turn"] != segments[index - 1][1]["turn"]:
                    wav_out.writeframes(gap_bytes)
                    byte_count += len(gap_bytes)
                start = byte_count / (RATE * 2)
                wav_out.writeframes(data)
                byte_count += len(data)
                end = byte_count / (RATE * 2)
                transcript.append({**meta, "start": start, "end": end})
                if not chapters or chapters[-1]["chapter"] != meta["chapter"]:
                    chapters.append(
                        {"chapter": meta["chapter"], "start": start, "title": meta["chapter_title"]}
                    )
        duration = byte_count / (RATE * 2)
        binary = shutil.which(ffmpeg) if ffmpeg else None
        if not binary:
            raise ValueError("Speech synthesis requires ffmpeg to encode MP3 audio")
        metadata = directory / "chapters.txt"
        lines = [";FFMETADATA1"]
        for i, chapter in enumerate(chapters):
            stop = chapters[i + 1]["start"] if i + 1 < len(chapters) else duration
            title = re.sub(r"[\n\r=;#\\]", " ", chapter["title"])
            lines.extend(
                [
                    "[CHAPTER]",
                    "TIMEBASE=1/1000",
                    f"START={round(chapter['start'] * 1000)}",
                    f"END={round(stop * 1000)}",
                    f"title={title}",
                ]
            )
        metadata.write_text("\n".join(lines))
        target = directory / "overview.mp3"
        command(
            [
                binary,
                "-y",
                "-v",
                "error",
                "-i",
                str(source),
                "-f",
                "ffmetadata",
                "-i",
                str(metadata),
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ac",
                "1",
                "-ar",
                str(RATE),
                "-c:a",
                "libmp3lame",
                "-b:a",
                MP3_BITRATE,
                # ID3v2.4 CHAP frames with long titles are unreadable in some ffmpeg
                # builds. Version 2.3 preserves bilingual titles and podcast chapters.
                "-id3v2_version",
                "3",
                str(target),
            ]
        )
        return Audio(target.read_bytes(), "audio/mpeg"), {
            "duration": duration,
            "transcript": transcript,
            "chapters": chapters,
            "format": "mp3",
        }
