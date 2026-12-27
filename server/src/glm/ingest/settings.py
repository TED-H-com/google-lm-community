from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class IngestSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    # Workers need just this AnswerSettings flag, independent of chat configuration.
    answer_bilingual_preview: bool = False
    max_upload_mb: float = Field(default=200, gt=0)
    allow_private_urls: bool = False
    fetch_timeout: float = Field(default=30, gt=0)
    fetch_redirects: int = Field(default=5, ge=0, le=20)
    extract_timeout: float = Field(default=120, gt=0)
    embedding_batch_size: int = Field(default=16, ge=1, le=64)
    keep_superseded_originals_days: int = Field(default=30, ge=0)
    ocr_max_pages: int = Field(default=40, ge=1)
    ocr_concurrency: int = Field(default=2, ge=1, le=8)
    ocr_max_retries: int = Field(default=2, ge=0, le=5)
    ocr_retry_backoff: float = Field(default=0.2, ge=0.0, le=30.0)
    transcription_base_url: str | None = None
    transcription_model: str | None = None
    transcription_api_key: SecretStr | None = None

    @property
    def max_bytes(self) -> int:
        return int(self.max_upload_mb * 1024 * 1024)
