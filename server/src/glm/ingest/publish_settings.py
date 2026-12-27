"""Publisher bounds. Storage accounting is deliberately approximate."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from glm.ingest.settings import IngestSettings


class PublishSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_PUBLISH_")

    max_upload_mb: float = Field(default=20, gt=0)
    max_text_mb: float = Field(default=16, gt=0)
    max_stored_mb: float = Field(default=2048, gt=0, le=1048576)
    max_pending: int = Field(default=4, ge=1, le=4)
    upload_seconds: float = Field(default=60, gt=0)

    @property
    def max_bytes(self) -> int:
        return min(int(self.max_upload_mb * 1024 * 1024), IngestSettings().max_bytes)

    @property
    def text_bytes(self) -> int:
        return int(self.max_text_mb * 1024 * 1024)

    @property
    def stored_bytes(self) -> int:
        return int(self.max_stored_mb * 1024 * 1024)


class PublishedTextTooLarge(ValueError):
    pass
