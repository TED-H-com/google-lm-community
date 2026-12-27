"""Best-effort public caption tracks, using the same guarded fetcher for every request."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from glm.dto import JsonObject
from glm.ingest.extract import Extracted, ExtractionError, normalize
from glm.ingest.fetch import Fetched, fetch
from glm.ingest.settings import IngestSettings
from glm.ingest.xml import parse_xml


def is_youtube(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
    }


async def transcript(page: Fetched, settings: IngestSettings) -> tuple[Extracted, Fetched]:
    try:
        match = re.search(r'"captionTracks"\s*:', page.data.decode("utf-8"))
        if not match:
            raise ValueError
        tracks, _ = json.JSONDecoder().raw_decode(page.data.decode("utf-8")[match.end() :].lstrip())
        # Never translate captions or silently select a Simplified Chinese translation.
        preferred = sorted(
            tracks,
            key=lambda t: (
                t.get("languageCode") not in {"zh-TW", "zh-Hant", "en"},
                t.get("kind") == "asr",
            ),
        )
        track = preferred[0]
        url = track["baseUrl"]
        if parse_qs(urlsplit(url).query).get("tlang"):
            raise ValueError
        raw = await fetch(url, settings)
        return captions(
            raw.data,
            {
                "caption_language": track.get("languageCode"),
                "final_url": page.final_url,
                "extraction": {
                    "method": "captions" if track.get("kind") == "asr" else "manual_captions",
                    "model": None,
                },
            },
        ), raw
    except Exception as exc:
        raise ExtractionError(
            "YouTube transcript is unavailable; upload a transcript "
            "or configure audio transcription"
        ) from exc


def captions(data: bytes, metadata: JsonObject) -> Extracted:
    """Extract retained caption bytes too, so reprocessing preserves time anchors."""
    root = parse_xml(data)
    text, segments = "", []
    for node in root.iter("text"):
        content = normalize("".join(node.itertext()))
        if text:
            text += "\n"
        start = len(text)
        text += content
        seconds = float(node.attrib.get("start", 0))
        segments.append(
            {
                "char_start": start,
                "char_end": len(text),
                "start_seconds": seconds,
                "end_seconds": seconds + float(node.attrib.get("dur", 0)),
            }
        )
    if not text:
        raise ExtractionError(
            "Stored caption track contains no text; refresh or upload a transcript"
        )
    return Extracted(
        text, {"segments": segments}, "youtube-captions-v1", "application/xml", metadata
    )
