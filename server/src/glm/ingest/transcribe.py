"""Optional OpenAI-compatible transcription; no model service is required for other sources."""

from typing import Protocol

import httpx

from glm.ingest.extract import Extracted, ExtractionError, normalize
from glm.ingest.settings import IngestSettings


class Transcriber(Protocol):
    async def transcribe(self, data: bytes, filename: str, media_type: str) -> Extracted: ...


class OpenAITranscriber:
    def __init__(self, settings: IngestSettings) -> None:
        self.settings = settings

    async def transcribe(self, data: bytes, filename: str, media_type: str) -> Extracted:
        settings = self.settings
        if not settings.transcription_base_url or not settings.transcription_model:
            raise ExtractionError(
                "Configure GLM_TRANSCRIPTION_BASE_URL and GLM_TRANSCRIPTION_MODEL "
                "(and GLM_TRANSCRIPTION_API_KEY if required) for audio/video"
            )
        headers = (
            {"Authorization": "Bearer " + settings.transcription_api_key.get_secret_value()}
            if settings.transcription_api_key
            else {}
        )
        try:
            async with httpx.AsyncClient(
                timeout=settings.extract_timeout, trust_env=False
            ) as client:
                response = await client.post(
                    settings.transcription_base_url.rstrip("/") + "/audio/transcriptions",
                    headers=headers,
                    files={"file": (filename or "recording", data, media_type)},
                    data={
                        "model": settings.transcription_model,
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": "segment",
                    },
                )
                response.raise_for_status()
                payload = response.json()
            text, segments = "", []
            for segment in payload.get("segments", []):
                content = normalize(segment["text"])
                if text:
                    text += "\n"
                start = len(text)
                text += content
                segments.append(
                    {
                        "char_start": start,
                        "char_end": len(text),
                        "start_seconds": segment["start"],
                        "end_seconds": segment["end"],
                    }
                )
            text = text or normalize(payload.get("text", ""))
            if not text.strip():
                raise ExtractionError("Transcription returned no text")
            return Extracted(
                text,
                {"segments": segments},
                "transcription-v1",
                media_type,
                {"extraction": {"method": "asr", "model": settings.transcription_model}},
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            if isinstance(exc, ExtractionError):
                raise
            raise ExtractionError(
                "Transcription failed; check endpoint, model and credentials"
            ) from exc
