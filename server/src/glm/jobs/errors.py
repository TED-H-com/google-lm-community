"""Public diagnostics for durable background records. Keep dependency text in logs."""

import logging
import re
from typing import LiteralString

import oracledb

from glm.db.sql import _causes, public_database_error
from glm.ingest.extract import UnsupportedMedia

logger = logging.getLogger(__name__)


class JobInputError(ValueError):
    """A handler's own fixed, user-actionable sentence."""

    def __init__(self, detail: LiteralString) -> None:
        self.detail = detail
        super().__init__(detail)


# Existing extractors, generators and validators also raise ValueError with third-party
# text. Only these complete messages (or bounded patterns below) are safe to persist.
_PUBLIC_MESSAGES = frozenset(
    {
        # Channel delivery codes
        "attachment_url_required",
        "file_too_large",
        "invalid_file_id",
        "invalid_attachment_url",
        "telegram_rejected",
        "invalid_file_path",
        "platform_deadline",
        "platform_unavailable",
        "file_download_failed",
        # Ingestion
        "A table row exceeds the embedding window; shorten or split the row",
        "Document contains only headings; add source text below a heading",
        "Document type declarations are not supported",
        "Embedding window must allow at least 80 tokens",
        "Heading or unbroken input leaves no room for source text",
        "Input is binary or its text encoding could not be determined",
        "Publisher extracted text exceeds the byte limit",
        "Configure GLM_TRANSCRIPTION_BASE_URL and GLM_TRANSCRIPTION_MODEL (and "
        "GLM_TRANSCRIPTION_API_KEY if required) for audio/video",
        "Configure GLM_TRANSCRIPTION_BASE_URL and GLM_TRANSCRIPTION_MODEL for audio/video",
        "Corrupt or unreadable image file",
        "Document archive expands beyond the 256 MB / 10000 entry limit",
        "Document is empty; no text could be extracted",
        "Image contains no legible text",
        "PDF is password-protected; upload an unlocked copy",
        "Stored caption track contains no text; refresh or upload a transcript",
        "Transcription failed; check endpoint, model and credentials",
        "Transcription returned no text",
        "URL exceeds the 4000-byte limit",
        "URL host did not resolve",
        "URL must use http or https with a host and no embedded credentials",
        "URL redirect limit exceeded",
        "URL redirect limit exceeded or missing redirect location",
        "URL resolves to a non-public address; private URLs are disabled",
        "URL response exceeds GLM_MAX_UPLOAD_MB",
        "YouTube transcript is unavailable; upload a transcript or configure audio transcription",
        "epub_limit_exceeded: EPUB exceeds extraction limits / EPUB 超過擷取限制",
        "image understanding is not configured; set vision = true on a model profile "
        "and defaults.vision in models.toml",
        "image_pixel_limit_exceeded: Image exceeds the OCR pixel limit / 影像超過 OCR 像素限制",
        "no text layer (scanned PDF); OCR returned no text on any page",
        "no text layer (scanned PDF); configure a profile with vision = true and "
        "defaults.vision in models.toml to enable OCR",
        "spreadsheet_limit_exceeded: Spreadsheet exceeds extraction limits / 試算表超過擷取限制",
        # Studio
        "model_timeout: Studio generation exceeded its time limit.",
        "All dialogue turns in chapter were unverified after repair",
        "Audio overview requires both speaker 1 and speaker 2",
        "Configure two speech voices for the requested language",
        "Context budget is too small for Studio schema and parameters",
        "Install google-lm[speech-edge] to use the edge speech provider",
        "Invalid speech configuration; check the models file",
        "Model did not compress source guides enough for the context budget",
        "No ready original passages match the selected sources and time window",
        "Notebook exceeds total token budget; select sources or increase GLM_STUDIO_TOTAL_TOKENS",
        "One evidence unit exceeds the context budget; increase GLM_STUDIO_CONTEXT_TOKENS",
        "Speech API key environment variable is missing",
        "Speech profile is not configured",
        "Speech profile needs base_url ending in /v1",
        "Speech retries exhausted",
        "Speech synthesis requires ffmpeg to encode MP3 audio",
        "Speech timeout must be finite and positive",
        "Studio context budget is too small for the schema, evidence and bounded "
        "continuation; choose a profile with a larger context window",
        "Studio prompt exceeds configured context budget; increase context or shorten instructions",
        "Studio total token budget exhausted; resume with a larger budget or choose fewer sources",
        "The edge speech provider requires ffmpeg to decode MP3 audio",
        "The model returned no valid grounded units after repair",
        "Unknown artifact kind",
        "Without ffmpeg, speech must return 24 kHz mono 16-bit PCM WAV; use fake or a "
        "WAV-capable endpoint",
        "ffmpeg could not decode or assemble speech audio",
        # Learning
        "Address returned XML that is not an RSS or Atom feed",
        "Configure GLM_SEARXNG_URL before enabling search watches or gap searches",
        "Deterministic learning model failure",
        "Digest needs one to eight cited statements",
        "Digest statement must be an object",
        "Every digest statement must cite supplied original passages",
        "Feed or sitemap is not valid XML",
        "Generated question or answer failed verification against passage",
        "Guide response has invalid field types or is empty",
        "Guide response must be a JSON object",
        "JSON feed needs an items list",
        "Learning fetch exceeds per-page byte limit",
        "Learning model input exceeds the bounded context; split it into smaller groups",
        "Learning model must return a JSON object",
        "Learning model response exceeds the structured-output limit",
        "Overview needs a nonempty summary",
        "Overview questions must be strings",
        "Overview topics and questions must be lists",
        "Overview topics need names and a list of source IDs",
        "SearXNG did not return valid JSON search results; enable its JSON format",
        "The guide input budget cannot fit one passage; increase guide_tokens",
        "Use a URL sitemap, not an unbounded sitemap index",
        "robots.txt denies automated access",
        "robots.txt disallows this URL",
        "robots.txt requests rate limiting; automatic fetch deferred",
    }
)

_CLASS_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,63}"
_PUBLIC_PATTERNS = (
    rf"Could not fetch URL \({_CLASS_NAME}\); check that it is reachable and public",
    rf"Learning fetch failed \({_CLASS_NAME}\); retry after backoff",
    r"Page [0-9]+ is out of range \(1\.\.[0-9]+\)",
    r"Source has 1 page, which exceeds the OCR limit of [0-9]+ pages \(GLM_OCR_MAX_PAGES\)",
    r"platform_http_[45][0-9]{2}",
    r"Section (?:outline|(?:section|compress):[0-9]+|map:[0-9]+:[0-9]+) "
    r"remained incomplete after continuation calls \(output was cut\)",
    r"Speech endpoint returned HTTP [1-5][0-9]{2}",
    r"Could not fetch URL \(HTTP [1-5][0-9]{2}\); check the address and access permissions",
    r"PDF has [0-9]+ pages \([0-9]+ without text\), which exceeds the OCR limit of "
    r"[0-9]+ pages \(GLM_OCR_MAX_PAGES\)",
    r"Studio total token budget exhausted: estimated full plan requires [0-9]+ tokens, "
    r"which exceeds studio_total_tokens \([0-9]+\); resume with a larger budget "
    "or choose fewer sources",
)


def _approved(message: str) -> bool:
    return message in _PUBLIC_MESSAGES or any(re.fullmatch(p, message) for p in _PUBLIC_PATTERNS)


def cached_model_failure(message: object) -> str:
    """Recheck older model checkpoints without logging the same failure again."""
    if isinstance(message, str) and (
        _approved(message)
        or re.fullmatch(rf"Background operation failed \({_CLASS_NAME}\)", message)
    ):
        return message
    return "Background operation failed (ModelError)"


def public_failure(
    exc: Exception, description: LiteralString = "Background operation failed"
) -> str:
    if isinstance(exc, JobInputError):
        return exc.detail
    if any(isinstance(cause, oracledb.Error) for cause in _causes(exc)):
        return public_database_error(exc)
    if isinstance(exc, UnsupportedMedia):
        # A declared MIME type can be arbitrary text. Preserve the known binary case.
        media = (
            " application/octet-stream"
            if str(exc).startswith("Detected unsupported type application/octet-stream;")
            else ""
        )
        return (
            f"Detected unsupported type{media}; upload a text, Markdown, HTML, PDF, Office, "
            "CSV/TSV, JSON/XML or EPUB document, or configure transcription for audio/video."
        )
    if len(exc.args) == 1 and isinstance(message := exc.args[0], str):
        if _approved(message):
            return message
        # The original suffix is provider text.
        if match := re.match(r"OCR failed on page [0-9]+ after [0-9]+ attempt\(s\): ", message):
            return match.group().removesuffix(": ")
    return f"{description} ({type(exc).__name__})"


def record_failure(exc: Exception) -> str:
    """For per-item errors handled here instead of propagated to the worker."""
    logger.warning("Background operation failed", exc_info=exc)
    return public_failure(exc)
