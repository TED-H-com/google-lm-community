"""Optional speech providers. Importing Studio never imports edge-tts."""

import asyncio
import importlib
import io
import math
import os
import shutil
import struct
import time
import tomllib
import wave
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from glm.llm.settings import ModelSettings


@dataclass(frozen=True)
class Audio:
    data: bytes
    media_type: str


class SpeechModel(Protocol):
    async def speak(self, text: str, voice: str, language: str) -> Audio: ...


class SpeechRetry(Exception):
    def __init__(self, seconds: float) -> None:
        self.seconds = max(0, seconds)
        super().__init__("Speech provider requested a retry")


MAX_RETRY_WAIT_SECONDS = 30.0


def retry_delay(value: str) -> float:
    try:
        return max(0, float(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError):
            return 2


DEFAULT_VOICES: dict[str, dict[str, list[str]]] = {
    "edge": {
        "en": ["en-US-AriaNeural", "en-US-GuyNeural"],
        "zh-Hant": ["zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural"],
    },
    "openai_compat": {
        "en": ["alloy", "echo"],
        "zh-Hant": ["alloy", "echo"],
    },
    "fake": {
        "en": ["tone-1", "tone-2"],
        "zh-Hant": ["tone-1", "tone-2"],
    },
}


class SpeechProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["fake", "edge", "openai_compat"]
    model: str = "tts-1"
    base_url: str | None = None
    api_key_env: str | None = None
    voices: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _apply_provider_default_voices(self) -> "SpeechProfile":
        if "voices" not in self.model_fields_set and not self.voices:
            defaults = DEFAULT_VOICES.get(self.provider, DEFAULT_VOICES["fake"])
            self.voices = {lang: list(names) for lang, names in defaults.items()}
        return self


def profile(selected: str | None) -> tuple[str, SpeechProfile] | None:
    path = ModelSettings().models_file.expanduser()
    if not path.exists():
        if selected:
            raise ValueError("Speech profile is not configured")
        return None
    data = tomllib.loads(path.read_text())
    speech = data.get("speech", {})
    name = selected or speech.get("default")
    if not name:
        return None
    raw = speech.get("profiles", {}).get(name)
    if raw is None:
        raise ValueError("Speech profile is not configured")
    try:
        return name, SpeechProfile.model_validate(raw)
    except ValueError as exc:
        raise ValueError("Invalid speech configuration; check the models file") from exc


def validate_config(
    name: str,
    config: SpeechProfile,
    language: str,
    *,
    host_voices: tuple[str | None, str | None] = ("", ""),
    ffmpeg: str = "ffmpeg",
) -> tuple[str, str]:
    voices = [v.strip() for v in config.voices.get(language, []) if v and v.strip()]
    resolved: list[str] = []
    for idx in range(2):
        raw_override = host_voices[idx] if idx < len(host_voices) else ""
        override = (raw_override or "").strip()
        if override:
            resolved.append(override)
        elif idx < len(voices):
            resolved.append(voices[idx])
        else:
            raise ValueError("Configure two speech voices for the requested language")
    if config.provider == "openai_compat":
        if not config.base_url:
            raise ValueError("Speech profile needs base_url ending in /v1")
        if config.api_key_env and not os.getenv(config.api_key_env):
            raise ValueError("Speech API key environment variable is missing")
    elif config.provider == "edge":
        try:
            importlib.import_module("edge_tts")
        except ImportError as exc:
            raise ValueError(
                "Install google-lm[speech-edge] to use the edge speech provider"
            ) from exc
    if not (ffmpeg and shutil.which(ffmpeg)):
        if config.provider == "edge":
            raise ValueError("The edge speech provider requires ffmpeg to decode MP3 audio")
        raise ValueError("Speech synthesis requires ffmpeg to encode MP3 audio")
    return resolved[0], resolved[1]


def validate_for_artifact(
    params: Any, language: str, ffmpeg: str = "ffmpeg"
) -> tuple[str, SpeechProfile, tuple[str, str]] | None:
    configured = profile(params.speech_profile)
    if not configured:
        return None
    name, config = configured
    hosts = getattr(params, "hosts", []) or []
    h1 = (getattr(hosts[0], "voice", None) or "") if len(hosts) > 0 else ""
    h2 = (getattr(hosts[1], "voice", None) or "") if len(hosts) > 1 else ""
    pair = validate_config(name, config, language, host_voices=(h1, h2), ffmpeg=ffmpeg)
    return name, config, pair


class FakeSpeech:
    """Deterministic PCM tones, duration scaled to text length; never described as speech."""

    async def speak(self, text: str, voice: str, language: str) -> Audio:
        rate = 24000
        duration = max(0.25, len(text) / (7 if language == "zh-Hant" else 16))
        frequency = 330 + sum(voice.encode()) % 300
        frames = bytearray()
        count = round(duration * rate)
        for i in range(count):
            fade = min(1, i / 240, (count - i) / 240)
            frames.extend(
                struct.pack("<h", int(4500 * fade * math.sin(2 * math.pi * frequency * i / rate)))
            )
        out = io.BytesIO()
        with wave.open(out, "wb") as stream:
            stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            stream.writeframes(frames)
        return Audio(out.getvalue(), "audio/wav")


class OpenAICompatSpeech:
    def __init__(self, config: SpeechProfile, timeout: float) -> None:
        self.config, self.timeout = config, timeout

    async def speak(self, text: str, voice: str, language: str) -> Audio:
        if not self.config.base_url:
            raise ValueError("Speech profile needs base_url ending in /v1")
        headers = {}
        if self.config.api_key_env:
            key = os.getenv(self.config.api_key_env)
            if not key:
                raise ValueError("Speech API key environment variable is missing")
            headers["Authorization"] = "Bearer " + key
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                self.config.base_url.rstrip("/") + "/audio/speech",
                headers=headers,
                json={
                    "model": self.config.model,
                    "input": text,
                    "voice": voice,
                    "response_format": "wav",
                },
            )
        if response.status_code in {429, 503}:
            raise SpeechRetry(retry_delay(response.headers.get("Retry-After", "2")))
        if not response.is_success:
            # Do not persist provider response bodies or credentials in job errors.
            raise ValueError(f"Speech endpoint returned HTTP {response.status_code}")
        return Audio(
            response.content, response.headers.get("content-type", "audio/wav").split(";")[0]
        )


def build(config: SpeechProfile, timeout: float) -> SpeechModel:
    if config.provider == "fake":
        return FakeSpeech()
    if config.provider == "edge":
        from glm.studio.speech_edge import EdgeSpeech

        return EdgeSpeech(timeout)
    return OpenAICompatSpeech(config, timeout)


async def speak_retry(
    model: SpeechModel, text: str, voice: str, language: str, retries: int, call_seconds: float
) -> Audio:
    if not math.isfinite(call_seconds) or call_seconds <= 0:
        raise ValueError("Speech timeout must be finite and positive")
    deadline = asyncio.get_running_loop().time() + call_seconds
    async with asyncio.timeout_at(deadline):
        for attempt in range(retries):
            try:
                return await model.speak(text, voice, language)
            except SpeechRetry as exc:
                remaining = deadline - asyncio.get_running_loop().time()
                if (
                    attempt == retries - 1
                    or not math.isfinite(exc.seconds)
                    or exc.seconds > MAX_RETRY_WAIT_SECONDS
                    or exc.seconds >= remaining
                ):
                    raise
                await asyncio.sleep(exc.seconds)
            except (httpx.TransportError, TimeoutError):
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(2**attempt)
    raise RuntimeError("Speech retries exhausted")


async def check_profile(
    profile_name: str,
    *,
    language: str = "en",
    ffmpeg: str | None = None,
    call_seconds: float | None = None,
    spool_dir: Path | None = None,
) -> dict[str, Any]:
    from glm.config import Settings
    from glm.studio import audio
    from glm.studio.settings import StudioSettings

    cfg = StudioSettings()
    resolved_ffmpeg = cfg.studio_ffmpeg if ffmpeg is None else ffmpeg
    resolved_timeout = cfg.studio_speech_timeout if call_seconds is None else call_seconds
    resolved_spool = (spool_dir or Settings().spool_dir).expanduser()
    configured = profile(profile_name)
    if not configured:
        raise ValueError("Speech profile is not configured")
    name, config = configured
    # Probe the requested language first, then every other language configured on the profile.
    languages_to_check: list[str] = []
    for lang in [language, *config.voices.keys()]:
        if lang and lang not in languages_to_check:
            languages_to_check.append(lang)

    model = build(config, resolved_timeout)
    overall_start = time.perf_counter()
    checks: list[dict[str, Any]] = []
    for lang in languages_to_check:
        v1, v2 = validate_config(name, config, lang, ffmpeg=resolved_ffmpeg)
        lang_voices: list[str] = []
        for v in [v1, v2, *(config.voices.get(lang) or [])]:
            v_clean = (v or "").strip()
            if v_clean and v_clean not in lang_voices:
                lang_voices.append(v_clean)
        probe_text = (
            "這是一句語音設定測試，用來確認語音合成與音訊格式是否正常。"
            if lang == "zh-Hant"
            else "This is a one-sentence probe to verify speech synthesis and audio encoding."
        )
        for voice_id in lang_voices:
            t0 = time.perf_counter()
            raw_audio = await speak_retry(
                model,
                probe_text,
                voice_id,
                lang,
                cfg.studio_speech_retries,
                resolved_timeout,
            )
            normalized = await asyncio.to_thread(
                audio.normalize_segment, raw_audio, resolved_ffmpeg, resolved_spool
            )
            elapsed = time.perf_counter() - t0
            with wave.open(io.BytesIO(normalized.data), "rb") as stream:
                duration = stream.getnframes() / stream.getframerate()
            checks.append(
                {
                    "language": lang,
                    "voice": voice_id,
                    "encoding": raw_audio.media_type,
                    "bytes": len(raw_audio.data),
                    "duration": round(duration, 3),
                    "elapsed_seconds": max(0.0001, round(elapsed, 4)),
                    "elapsed_ms": max(0.1, round(elapsed * 1000, 2)),
                }
            )
    total_elapsed = time.perf_counter() - overall_start
    primary = next((c for c in checks if c["language"] == language), checks[0])
    return {
        "profile": name,
        "provider": config.provider,
        "model": config.model,
        "language": primary["language"],
        "languages": languages_to_check,
        "voice": primary["voice"],
        "voices": [c["voice"] for c in checks],
        "encoding": primary["encoding"],
        "bytes": sum(c["bytes"] for c in checks),
        "duration": round(sum(c["duration"] for c in checks), 3),
        "elapsed_seconds": max(0.0001, round(total_elapsed, 4)),
        "elapsed_ms": max(0.1, round(total_elapsed * 1000, 2)),
        "checks": checks,
    }
