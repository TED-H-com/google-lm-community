"""edge-tts (LGPLv3) is an isolated optional dependency, loaded on selection."""

import importlib
import math

from glm.studio.speech import Audio, SpeechRetry, retry_delay


class EdgeSpeech:
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    async def speak(self, text: str, voice: str, language: str) -> Audio:
        try:
            edge = importlib.import_module("edge_tts")
            aiohttp = importlib.import_module("aiohttp")
        except ImportError as exc:
            raise ValueError(
                "Install google-lm[speech-edge] to use the edge speech provider"
            ) from exc
        # edge-tts 7.3 validates integer timeouts, while process settings allow floats.
        communicator = edge.Communicate(
            text, voice, receive_timeout=max(1, math.ceil(self.timeout))
        )
        data = bytearray()
        try:
            async for chunk in communicator.stream():
                if chunk["type"] == "audio":
                    data.extend(chunk["data"])
        except aiohttp.ClientResponseError as exc:
            if exc.status in {429, 503}:
                value = (exc.headers or {}).get("Retry-After", "2")
                raise SpeechRetry(retry_delay(value)) from exc
            raise ValueError(f"Edge speech returned HTTP {exc.status}") from exc
        except aiohttp.ClientError as exc:
            raise SpeechRetry(2) from exc
        if not data:
            raise ValueError("Edge speech returned no audio")
        return Audio(bytes(data), "audio/mpeg")
